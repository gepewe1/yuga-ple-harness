"""Agent loop for the PLE harness.

Design (verifier-first, per the competition rubric):

1. **Ground** — before the first model call, list the task workdir so the
   model starts from the actual project files, not guesses.
2. **Plan** — the system prompt makes the model state the deliverables and a
   checklist extracted from the instruction before touching anything.
3. **Act** — a tool loop over the evaluator bridge (exec / read_file /
   write_file / http for task MCP servers). Tool outputs are truncated
   head+tail; old tool results are digested once the context grows.
4. **Verify** — when the model signals it is finished, the harness re-reads
   the files the session wrote and runs an independent verification pass
   (fresh short context): deliverables are checked against the instruction
   checklist. Defects go back into the loop for one repair round.
5. **Finish** — always end with a `done` frame carrying a clear summary, even
   on cancellation or error, so whatever is in the container gets graded.

Every model call is reported to the evaluator with a `usage` frame, and the
loop budgets itself against `limits.agent_timeout_sec` with a safety reserve.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shlex
import time

from model import make_client

MAX_OUTPUT_CHARS = 8_000          # per tool result kept in context
CONTEXT_DIGEST_AFTER = 24         # tool results before old ones are digested
RESERVE_SEC = 120                 # stop starting new work this long before the limit
DEFAULT_MAX_TURNS = 60

TOOLS = [
    {"type": "function", "function": {
        "name": "exec",
        "description": "Run a bash command inside the task container (working directory is the task workdir). Use for inspecting files, running calculations (python3 is available), and checking your own outputs.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "timeout_sec": {"type": "integer", "description": "Seconds, default 120"}},
         "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file from the task container (text is returned decoded; binary comes back noted as base64).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Write a text file into the task container, creating parent directories. Use this for deliverables.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "http",
        "description": "Send an HTTP request to one of the task's MCP server URLs (listed in the task message). This is the ONLY way to reach the task's project applications (documents, spreadsheets, email, CAD): they are MCP servers, not files — never try to cat/curl them via exec. Speak JSON-RPC: POST initialize, then notifications/initialized, tools/list, tools/call; reuse the Mcp-Session-Id response header via the headers argument.",
        "parameters": {"type": "object", "properties": {
            "method": {"type": "string"},
            "url": {"type": "string"},
            "body": {"type": "string", "description": "Request body as text (JSON-RPC for MCP calls)"},
            "headers": {"type": "object", "description": "Extra headers, e.g. {\"Mcp-Session-Id\": \"...\", \"MCP-Protocol-Version\": \"...\"}"}},
         "required": ["method", "url"]}}},
    {"type": "function", "function": {
        "name": "finish",
        "description": "Call when every deliverable is written and checked. The harness then runs its own verification pass before ending the task.",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string", "description": "What was produced and where the files live"}},
         "required": ["summary"]}}},
]

SYSTEM_PROMPT = """You are an autonomous professional-engineering agent working inside an isolated task container. You receive one engineering task and must produce the deliverable files it asks for, in the workdir, before time runs out.

Method:
1. First inspect the project: list files, read the instruction documents and every input file that matters (drawings data, spreadsheets, specs). Extract an explicit checklist of deliverables, formats, and binding constraints (codes, limits, safety requirements).
2. Do the engineering work with tools. Prefer computing with exec (python3) over mental arithmetic; save intermediate calculations as files so they can be checked.
3. Write deliverables with write_file at the EXACT paths the task instruction names. Graders read only specific deliverable paths, almost always under /app/files/... (e.g. /app/files/<project>/output/solution.py) or /filesystem/.../output/submission.zip — a file in the workdir root or anywhere else scores zero. Extract the exact deliverable path(s) from the instruction (including any output/ subfolder and exact filename) before writing, and write there. A relative path like output/solution.py means <workdir>/output/solution.py. Write a first draft deliverable by half your turn budget, then improve it; never spend the whole budget inspecting inputs. If the instruction truly names no path, write under /app/files/. Prefer plain text formats (.md, .csv, .txt, .json) unless the task names another format. NEVER call finish before at least one deliverable file exists at its expected path; a summary in chat is not a deliverable.
4. Before finishing, re-read each deliverable and check it against your checklist: every required item present, numbers consistent, units stated, constraints satisfied. Fix anything that fails.
5. Call finish with a summary of what was produced and where.

Safety and correctness outrank completeness: a deliverable that violates a stated hard constraint is worse than one that honestly flags the constraint as unmet. Never invent input data; if something is missing, say so in the deliverable.

MCP project applications: if the task message lists MCP servers, the project data (documents, spreadsheets, email, CAD) lives behind those servers, NOT in the filesystem, and exec has no network route to them. Your FIRST tool call on such a task is the http initialize POST below — do not inspect the filesystem for MCP data first, and never cat a deliverable file (e.g. mcp.txt) before you have written it: it does not exist until you create it from the MCP tool's answer. Reach the servers only with the http tool, speaking JSON-RPC 2.0: POST {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"ple-harness","version":"1.0"}}} to the server URL, note the Mcp-Session-Id response header, POST notifications/initialized, then tools/list to discover the app tools and tools/call to use them, passing Mcp-Session-Id (and MCP-Protocol-Version from initialize) in headers on every later call."""

VERIFY_PROMPT = """You are an independent verifier. Below is a task instruction and the current content of the deliverable files an agent produced. Check them strictly against the instruction: every required deliverable and section present, formats as asked, numbers internally consistent, stated constraints and safety limits respected, no placeholder text.

Reply with exactly one of:
- "OK" on its own line, if the deliverables satisfy the instruction.
- "DEFECTS:" followed by a numbered list of concrete, fixable defects.

Task instruction:
{instruction}

Deliverables:
{deliverables}"""


class Cancelled(Exception):
    pass


class Bridge:
    """Speaks the serve protocol to the evaluator over the WebSocket."""

    def __init__(self, ws):
        self.ws = ws
        self.n = 0
        self.pending: dict[str, asyncio.Future] = {}
        self.cancelled = False
        self.cancel_event = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    def _signal_cancel(self):
        self.cancelled = True
        self.cancel_event.set()
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(Cancelled())

    async def _read(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg.get("type") == "cancel":
                    self._signal_cancel()
                elif msg.get("type") == "result":
                    fut = self.pending.pop(msg.get("id"), None)
                    if fut and not fut.done():
                        fut.set_result(msg)
        except Exception:
            self._signal_cancel()

    async def call(self, request: dict) -> dict:
        if self.cancelled:
            raise Cancelled()
        self.n += 1
        rid = str(self.n)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self.ws.send(json.dumps({**request, "id": rid}))
        return await fut

    async def send(self, msg: dict) -> None:
        await self.ws.send(json.dumps(msg))

    async def log(self, text: str) -> None:
        await self.send({"type": "log", "text": text})

    async def usage(self, reply) -> None:
        await self.send({
            "type": "usage", "model": reply.model,
            "input_tokens": int(reply.input_tokens),
            "output_tokens": int(reply.output_tokens),
            "cache_read_tokens": int(reply.cache_read_tokens),
        })

    async def close(self):
        self.reader.cancel()


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... [{len(text) - limit} chars truncated] ...\n" + text[-half:]


def _digest_old_results(messages: list) -> None:
    """Replace the content of older tool results with a short digest."""
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    for i in tool_idx[:-CONTEXT_DIGEST_AFTER]:
        m = messages[i]
        if len(m["content"]) > 200 and not m["content"].startswith("[digested"):
            m["content"] = f"[digested: {m.get('name', 'tool')} result, {len(m['content'])} chars]"


class Agent:
    def __init__(self, ws, task: dict):
        self.bridge = Bridge(ws)
        self.task = task
        self.client = make_client()
        self.workdir = task.get("workdir", "/app")
        self.deadline = None
        limit = (task.get("limits") or {}).get("agent_timeout_sec")
        if limit:
            self.deadline = time.monotonic() + int(limit)
        self.max_turns = int(__import__("os").environ.get("PLE_MAX_TURNS", DEFAULT_MAX_TURNS))
        self.written: list[str] = []
        self.summary = "Nothing delivered yet."
        self.mcp_servers = task.get("mcp_servers") or []

    def time_left(self) -> float:
        if self.deadline is None:
            return float("inf")
        return self.deadline - time.monotonic()

    # -- tool execution -----------------------------------------------------

    def _mcp_guard(self, name: str, args: dict) -> str | None:
        """Block the observed failure: cat-ing for MCP data in the filesystem.

        Prompt text alone did not stop it (kit check run #5), so intercept
        deterministically: on an MCP task, exec/read_file aimed at mcp.txt
        before it is written, or exec curl/wget to an MCP URL, returns
        guidance instead of running.
        """
        if not self.mcp_servers:
            return None
        target = ""
        if name == "exec":
            target = args.get("command", "")
        elif name == "read_file":
            target = args.get("path", "")
        else:
            return None
        urls = [s.get("url", "") for s in self.mcp_servers]
        unwritten_mcp_txt = ("mcp.txt" in target
                             and not any(p.endswith("mcp.txt") for p in self.written))
        exec_to_mcp = name == "exec" and any(u and u in target for u in urls)
        if unwritten_mcp_txt or exec_to_mcp:
            listing = ", ".join(f"{s.get('name', 'apps')}: {s.get('url', '')}"
                                for s in self.mcp_servers)
            return json.dumps({"ok": False, "error":
                "Blocked: MCP data is not in the filesystem and mcp.txt does "
                "not exist until you write it. Use the http tool now: POST "
                "JSON-RPC initialize to the MCP server URL, then "
                "notifications/initialized, tools/list, tools/call. "
                f"Servers: {listing}"})
        return None

    async def run_tool(self, name: str, args: dict) -> str:
        b = self.bridge
        required = {"exec": "command", "read_file": "path",
                    "write_file": "path", "http": "url"}.get(name)
        if required and not args.get(required):
            return json.dumps({"ok": False, "error":
                f"missing required argument {required} for {name}; retry with it"})
        if name == "write_file" and "content" not in args:
            return json.dumps({"ok": False, "error":
                "missing required argument content for write_file; retry with it"})
        blocked = self._mcp_guard(name, args)
        if blocked is not None:
            return blocked
        if name == "exec":
            r = await b.call({"type": "exec", "command": args["command"],
                              "timeout_sec": int(args.get("timeout_sec", 120))})
            return json.dumps({"exit_code": r.get("exit_code"),
                               "output": _truncate(r.get("output", "")),
                               "timed_out": r.get("timed_out", False)})
        if name == "read_file":
            r = await b.call({"type": "read_file", "path": args["path"]})
            if not r.get("ok"):
                return json.dumps({"ok": False, "error": r.get("error", "read failed")})
            raw = base64.b64decode(r.get("content_b64", ""))
            try:
                text = raw.decode("utf-8")
                return json.dumps({"ok": True, "content": _truncate(text)})
            except UnicodeDecodeError:
                return json.dumps({"ok": True, "binary": True, "size": len(raw),
                                   "note": "binary file; use exec for inspection"})
        if name == "write_file":
            data = args.get("content", "").encode()
            r = await b.call({"type": "write_file", "path": args["path"],
                              "content_b64": base64.b64encode(data).decode(), "append": False})
            if r.get("ok") and args["path"] not in self.written:
                self.written.append(args["path"])
            return json.dumps({"ok": bool(r.get("ok")), "size": r.get("size"),
                               "error": r.get("error")})
        if name == "http":
            body = args.get("body", "")
            headers = {"Content-Type": "application/json",
                       "Accept": "application/json, text/event-stream"}
            if isinstance(args.get("headers"), dict):
                headers.update({str(k): str(v) for k, v in args["headers"].items()})
            r = await b.call({"type": "http", "method": args.get("method", "GET"),
                              "url": args["url"],
                              "body_b64": base64.b64encode(body.encode()).decode() if body else "",
                              "headers": headers})
            out = {"ok": r.get("ok"), "status": r.get("status"),
                   "headers": r.get("headers") or {}}
            if r.get("body_b64"):
                try:
                    out["body"] = _truncate(base64.b64decode(r["body_b64"]).decode("utf-8", "replace"))
                except Exception:
                    out["body"] = "[undecodable body]"
            if r.get("error"):
                out["error"] = r["error"]
            return json.dumps(out)
        return json.dumps({"ok": False, "error": f"unknown tool {name}"})

    # -- main loop ----------------------------------------------------------

    async def run(self) -> None:
        b = self.bridge
        loop_task = asyncio.create_task(self._loop())
        cancel_task = asyncio.create_task(b.cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {loop_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            if cancel_task in done and not loop_task.done():
                # Cancel must produce `done` within 10 s even while a model
                # call or tool request is in flight: stop the loop now
                # instead of waiting for the in-flight call to return.
                loop_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(loop_task), timeout=3)
                except (Exception, asyncio.CancelledError):
                    pass
                await b.log("cancelled by evaluator; finishing with current state")
            elif loop_task in done:
                exc = loop_task.exception()
                if isinstance(exc, Cancelled):
                    await b.log("cancelled by evaluator; finishing with current state")
                elif exc is not None:  # never die silently: deliverables still grade
                    await b.log(f"agent error: {exc!r}")
                    self.summary = f"Ended early after an internal error ({exc!r}). " + self.summary
        finally:
            cancel_task.cancel()
            if not loop_task.done():
                loop_task.cancel()
            try:
                await asyncio.wait_for(
                    b.send({"type": "done", "final_message": self.summary}), timeout=5)
            except Exception:
                pass
            await b.close()

    async def _loop(self) -> None:
        b = self.bridge
        instruction = self.task.get("instruction", "")
        listing = await self.run_tool("exec", {"command": "ls -la; echo ---; find . -maxdepth 2 -type f | head -100"})
        mcp_servers = self.task.get("mcp_servers") or []
        mcp_note = ""
        if mcp_servers:
            mcp_note = (
                "\nMCP servers for this task (project applications; reach ONLY "
                "via the http tool with JSON-RPC, never via exec/files):\n"
                + "\n".join(f"- {s.get('name', 'apps')}: {s.get('url', '')}"
                            for s in mcp_servers)
                + "\nYour first tool call MUST be POSTing initialize to that "
                  "URL with the http tool, then notifications/initialized "
                  "and tools/list. Do not cat any file looking for MCP data.\n")
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content":
                f"Task instruction:\n{instruction}\n\nWorkdir: {self.workdir}\n"
                f"{mcp_note}"
                f"Initial listing (exec result):\n{listing}\n\n"
                "Begin: state your deliverable checklist, then do the work."},
        ]
        # Marker so the finish guard can tell deliverables written during
        # this session from input files that were already in the container.
        await self.run_tool("exec", {"command": "touch /tmp/.ple_session_start"})
        verified = False
        turn = 0
        try:
            await self._turns(instruction, messages)
        except Cancelled:
            raise
        except Exception:
            await self._salvage(instruction)
            raise
        await self._salvage(instruction)

    async def _turns(self, instruction: str, messages: list) -> None:
        b = self.bridge
        verified = False
        warned_half = False
        turn = 0
        while turn < self.max_turns:
            if b.cancelled:
                raise Cancelled()
            if self.time_left() < RESERVE_SEC:
                await b.log("time reserve reached; finishing")
                break
            turn += 1
            if not warned_half and turn >= max(1, self.max_turns // 2):
                warned_half = True
                # Probe #11: the model spent all 30 turns OCR-ing drawings
                # and never wrote a deliverable. At half budget, force a
                # draft onto the graded path before more inspection.
                if not await self._created_deliverables(instruction):
                    exact = self._deliverable_paths(instruction)
                    where = (" ".join(exact) if exact else
                             "<workdir>/output/<deliverable file>")
                    await b.log("half turn budget used, no deliverable yet; "
                                "injecting draft warning")
                    messages.append({"role": "user", "content":
                        f"WARNING: half your turn budget is used ({turn}/"
                        f"{self.max_turns}) and NO deliverable exists yet at "
                        f"the graded path(s): {where}. Stop inspecting inputs. "
                        "Write a complete first-draft deliverable NOW with "
                        "write_file at that exact path using what you already "
                        "know (state assumptions explicitly where data is "
                        "missing), verify it exists with exec ls, then use "
                        "the remaining turns to improve it. A draft on the "
                        "graded path scores; perfect analysis with no file "
                        "scores zero."})
            _digest_old_results(messages)
            reply = await self.client.chat(messages, TOOLS)
            await b.usage(reply)
            assistant = {"role": "assistant", "content": reply.text}
            if reply.tool_calls:
                assistant["tool_calls"] = [
                    {"id": tc.id, "name": tc.name, "args": tc.args,
                     "thought_signature": tc.thought_signature} for tc in reply.tool_calls
                ]
            messages.append(assistant)
            if not reply.tool_calls:
                messages.append({"role": "user", "content":
                    "You sent no tool call. If the deliverables are complete, call finish; "
                    "otherwise continue with the tools."})
                continue
            finished = None
            for tc in reply.tool_calls:
                if tc.name == "finish":
                    finished = tc.args.get("summary", "")
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": "finish",
                                     "content": json.dumps({"ok": True})})
                else:
                    result = await self.run_tool(tc.name, tc.args)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                                     "content": result})
            if finished is not None:
                self.summary = finished
                # Probe failure: finish was accepted with zero files under
                # files/ (rejection cap of 3, broad-root check, and loop
                # exits all bypassed the guard). Reject finish until the
                # EXACT deliverable path(s) from the instruction exist;
                # the turn cap bounds this, and _salvage covers loop exits.
                created = await self._created_deliverables(instruction)
                if not created:
                    await b.log("finish rejected: no deliverable at graded path yet")
                    exact = self._deliverable_paths(instruction)
                    where = (" ".join(exact) if exact else
                             "/app/files/<project>/output/<file> or "
                             "/filesystem/.../output/submission.zip")
                    messages.append({"role": "user", "content":
                        "FINISH REJECTED: no deliverable exists at the graded "
                        f"path(s): {where}. Files anywhere else score zero. "
                        "Write the deliverable NOW with write_file at that exact "
                        "path (full content, not a placeholder; if you already "
                        "wrote it elsewhere, copy it there with exec cp), verify "
                        "with exec ls, then call finish again."})
                    continue
                if verified or not self.written:
                    break
                defects = await self._verify(instruction)
                if defects is None:
                    break
                verified = True
                await b.log(f"verification found defects: {defects[:300]}")
                messages.append({"role": "user", "content":
                    f"Independent verification of your deliverables found these defects:\n{defects}\n"
                    "Fix them, re-check, then call finish again."})
        else:
            await b.log("max turns reached; finishing")

    def _deliverable_paths(self, instruction: str) -> list[str]:
        """Exact graded paths named in the instruction, if any.

        Capture copies only the task's listed deliverable paths, so a file
        anywhere else under /app/files scores zero. Prefer paths with an
        output/submission segment; otherwise file-like paths outside any
        input folder. Instructions often name only a RELATIVE path
        (probe #11: "output/solution.py" with workdir
        /app/files/<project>); resolve those against the workdir, or the
        guard/salvage never learn their destination.
        """
        found = []
        for raw in re.findall(r"(?:/app/files|/filesystem)/[^\s'\"`\)\]\},;]+",
                              instruction or ""):
            p = raw.rstrip(".:`")
            if p not in found and "/input" not in p:
                found.append(p)
        for raw in re.findall(
                r"(?<![\w/.-])(?:\./)?(?:output|submission)/"
                r"[^\s'\"`\)\]\},;]+", instruction or ""):
            rel = raw.rstrip(".:`").removeprefix("./")
            if not re.search(r"\.[A-Za-z0-9]{1,8}$", rel):
                continue  # bare folder mention, not a deliverable file
            p = self.workdir.rstrip("/") + "/" + rel
            if p not in found and "/input" not in p:
                found.append(p)
        strong = [p for p in found if "/output/" in p or "/submission/" in p]
        if strong:
            return strong
        return [p for p in found
                if re.search(r"\.[A-Za-z0-9]{1,8}$", p)]

    async def _created_deliverables(self, instruction: str = "") -> list[str]:
        """Deliverables present at the graded path(s).

        With exact paths in the instruction, only those count. Without
        them, fall back to files created this session under graded roots
        (covers exec-created zips that never pass through write_file).
        """
        exact = self._deliverable_paths(instruction)
        if exact:
            # Existence is not enough: tasks ship an unchanged stub at the
            # deliverable path, and capture diffs against baseline, so a
            # stub older than the session marker must NOT count (probe
            # #11) — only files written this session do.
            tests = "; ".join(
                f"test -f {shlex.quote(p)} && "
                f"test {shlex.quote(p)} -nt /tmp/.ple_session_start && "
                f"echo {shlex.quote(p)}"
                for p in exact)
            r = await self.run_tool("exec", {"command": tests + "; true"})
        else:
            r = await self.run_tool("exec", {"command":
                "find /app/files /filesystem /app/output -type f "
                "-newer /tmp/.ple_session_start 2>/dev/null | head -20"})
        try:
            out = json.loads(r).get("output", "")
        except json.JSONDecodeError:
            return []
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    async def _salvage(self, instruction: str) -> None:
        """Last resort: never end with nothing at the graded path.

        Loop exits that skip the finish guard (turn cap, time reserve,
        model error, stubborn finish) scored 0 with empty artifacts.
        If an exact deliverable is missing, copy the best file the agent
        did write there; if it wrote nothing, leave the summary there.
        Never overwrites a deliverable written this session, but DOES
        overwrite an unchanged pre-existing stub (mtime not newer than
        the session marker), which capture would otherwise drop.
        """
        try:
            exact = self._deliverable_paths(instruction)
            if not exact:
                return
            present = await self._created_deliverables(instruction)
            for dst in exact:
                if dst in present:
                    continue
                base = dst.rsplit("/", 1)[-1]
                ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
                src = next((p for p in reversed(self.written)
                            if p.rsplit("/", 1)[-1] == base), None) or \
                    next((p for p in reversed(self.written)
                          if p.lower().endswith("." + ext)), None) or \
                    (self.written[-1] if self.written else None)
                if ext == "zip":
                    # A renamed text/script file is not a zip: graders that
                    # open submission.zip would reject it. Copy only a
                    # source that is already a valid zip; otherwise build
                    # a valid zip from the summary plus the agent's files.
                    code = (
                        "import os,shutil,sys,zipfile\n"
                        "dst,summary,src=sys.argv[1],sys.argv[2],sys.argv[3]\n"
                        "files=sys.argv[4:]\n"
                        "os.makedirs(os.path.dirname(dst),exist_ok=True)\n"
                        "if src and src!=dst and zipfile.is_zipfile(src):\n"
                        "    shutil.copyfile(src,dst)\n"
                        "else:\n"
                        "    seen=set()\n"
                        "    with zipfile.ZipFile(dst,'w',zipfile.ZIP_DEFLATED) as z:\n"
                        "        z.writestr('summary.txt',summary)\n"
                        "        seen.add('summary.txt')\n"
                        "        for p in files:\n"
                        "            if p==dst or not os.path.isfile(p):\n"
                        "                continue\n"
                        "            arc=os.path.basename(p) or 'file'\n"
                        "            stem,dot,suf=arc.rpartition('.')\n"
                        "            n=1\n"
                        "            while arc in seen:\n"
                        "                n+=1\n"
                        "                arc=(f'{stem}_{n}.{suf}' if dot else f'{arc}_{n}')\n"
                        "            seen.add(arc)\n"
                        "            z.write(p,arc)\n")
                    relevant = list(dict.fromkeys(reversed(self.written)))[:20]
                    args = " ".join(shlex.quote(a) for a in
                                    [dst, self.summary, src or "", *relevant])
                    await self.run_tool("exec", {"command":
                        f"python3 -c {shlex.quote(code)} {args}"})
                elif src and src != dst:
                    await self.run_tool("exec", {"command":
                        f"mkdir -p {shlex.quote(dst.rsplit('/', 1)[0])} && "
                        f"cp -- {shlex.quote(src)} {shlex.quote(dst)}"})
                else:
                    text = self.summary
                    if ext == "py":
                        text = "\n".join("# " + ln for ln in text.splitlines())
                    await self.run_tool("write_file",
                                        {"path": dst, "content": text + "\n"})
                await self.bridge.log(f"salvage: deliverable placed at {dst}")
        except Exception:
            pass  # salvage must never mask the original outcome

    async def _verify(self, instruction: str) -> str | None:
        """Re-read written deliverables and check them against the instruction.

        Returns None if verification passes (or cannot run), else the defects.
        """
        b = self.bridge
        chunks = []
        for path in self.written[:4]:
            r = await self.run_tool("read_file", {"path": path})
            try:
                content = json.loads(r).get("content", r)
            except json.JSONDecodeError:
                content = r
            chunks.append(f"--- {path} ---\n{content}")
        if not chunks:
            return None
        prompt = VERIFY_PROMPT.format(instruction=_truncate(instruction, 4000),
                                      deliverables=_truncate("\n\n".join(chunks), 12000))
        reply = await self.client.chat([{"role": "user", "content": prompt}], [])
        await b.usage(reply)
        text = reply.text.strip()
        if text.upper().startswith("OK"):
            return None
        return text or None
