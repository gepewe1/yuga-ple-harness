#!/usr/bin/env python3
"""PNG decoder + ASCII viewer (stdlib only). Usage:
  python3 imgtool.py FILE [crop x0 y0 x1 y1] [cols] [invert]
  crop coords in image pixels (x0,y0 top-left). cols default 200.
  invert=1 to invert (default 1 for dark-bg drawings).
"""
import struct, zlib, sys

def read_png(path):
    with open(path,'rb') as f:
        d=f.read()
    assert d[:8]==b'\x89PNG\r\n\x1a\n'
    pos=8; width=height=None; idat=b''; bd=ct=None
    while pos<len(d):
        ln=struct.unpack('>I',d[pos:pos+4])[0]
        typ=d[pos+4:pos+8]
        chunk=d[pos+8:pos+8+ln]
        if typ==b'IHDR':
            width=struct.unpack('>I',chunk[0:4])[0]
            height=struct.unpack('>I',chunk[4:8])[0]
            bd=chunk[8]; ct=chunk[9]
        elif typ==b'IDAT':
            idat+=chunk
        pos+=12+ln
    raw=zlib.decompress(idat)
    return width,height,bd,ct,raw

def paeth(a,b,c):
    p=a+b-c; pa=abs(p-a); pb=abs(p-b); pc=abs(p-c)
    if pa<=pb and pa<=pc: return a
    elif pb<=pc: return b
    else: return c

def defilter(raw,w,h,bd,ct):
    ch={0:1,2:3,3:1,4:2,6:4}[ct]
    bpp=ch*(bd//8); stride=w*ch*(bd//8)
    out=bytearray(); prev=bytearray(stride); pos=0
    for y in range(h):
        ft=raw[pos]; pos+=1
        line=bytearray(raw[pos:pos+stride]); pos+=stride
        cur=bytearray(stride)
        for i in range(stride):
            x=line[i]
            a=cur[i-bpp] if i>=bpp else 0
            b=prev[i]
            c=prev[i-bpp] if i>=bpp else 0
            if ft==0: v=x
            elif ft==1: v=(x+a)&255
            elif ft==2: v=(x+b)&255
            elif ft==3: v=(x+((a+b)>>1))&255
            elif ft==4: v=(x+paeth(a,b,c))&255
            cur[i]=v
        out+=cur; prev=cur
    return bytes(out)

def load(path):
    w,h,bd,ct,raw=read_png(path)
    data=defilter(raw,w,h,bd,ct)
    return w,h,data  # RGBA bytes, 4 per pixel

def px(data,w,x,y):
    i=(y*w+x)*4
    return data[i],data[i+1],data[i+2],data[i+3]

def main():
    path=sys.argv[1]
    w,h,data=load(path)
    invert=1
    cols=200
    x0,y0,x1,y1=0,0,w,h
    args=sys.argv[2:]
    if args and args[0]=='crop':
        x0=int(args[1]); y0=int(args[2]); x1=int(args[3]); y1=int(args[4])
        args=args[5:]
    if args:
        cols=int(args[0]); args=args[1:]
    if args:
        invert=int(args[0]); args=args[1:]
    cw=x1-x0; ch=y1-y0
    rows=int(cols*ch/cw/2)
    if rows<1: rows=1
    chars=' .:-=+*#%@'
    print(f'FILE {path} full={w}x{h} crop=({x0},{y0})-({x1},{y1}) {cw}x{ch} cols={cols} rows={rows} invert={invert}')
    for r in range(rows):
        line=''
        for c in range(cols):
            px_x=int(x0+c*(cw-1)/max(1,cols-1))
            px_y=int(y0+r*(ch-1)/max(1,rows-1))
            R,G,B,A=px(data,w,px_x,px_y)
            lum=(R+G+B)//3
            if invert: lum=255-lum
            line+=chars[min(9,lum*10//256)]
        print(line)

if __name__=='__main__':
    main()
