#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright 2026 Tomasz Pacholek
# SPDX-License-Identifier: Apache-2.0
"""
altium_ibom.py - generuje interaktywny BOM (jeden plik HTML) z pliku Altium .PcbDoc.

Uzycie:
    python altium_ibom.py                      # pierwszy *.PcbDoc w folderze skryptu
    python altium_ibom.py PCB1.PcbDoc          # wskazany plik
    python altium_ibom.py PCB1.PcbDoc -o BOM/ibom.html
    python altium_ibom.py -p Inny.PrjPcb          # warianty z innego pliku projektu

Dane (pozycje, obrot, strona, pady, silkscreen, obrys plytki, Comment, opis)
sa czytane bezposrednio z .PcbDoc - nie trzeba eksportowac Pick&Place.
Warianty ([ProjectVariantN]) sa czytane z .PrjPcb: Not Fitted -> DNP,
Alternate Part / zmiana parametru Comment -> inna wartosc.

W HTML: jezyk PL/EN, motyw jasny/ciemny, lista zbiorcza (grupy po
wartosci + footprincie) albo pojedyncza (wiersz na element), wybor wariantu.
Wybor pozycji podswietla na plytce wszystkie elementy o tej wartosci
(pomaranczowe), a wybrany pojedynczy element - na czerwono.

Wymaga tylko Pythona 3.7+ (bez dodatkowych bibliotek).
"""
import argparse
import datetime
import glob
import json
import math
import os
import re
import struct
import sys

MIL2MM = 0.0254
IU2MM = MIL2MM / 10000.0  # wewnetrzna jednostka Altium = 1/10000 mil

# Numery warstw Altium (format V6)
L_TOP, L_BOTTOM, L_TOP_OVERLAY, L_BOTTOM_OVERLAY, L_MULTI = 1, 32, 33, 34, 74


# --------------------------------------------------------------------------
# Minimalny czytnik OLE Compound File (format kontenera plikow Altium *Doc)
# --------------------------------------------------------------------------
class CompoundFile:
    END = 0xFFFFFFFA

    def __init__(self, path):
        with open(path, 'rb') as f:
            self.d = d = f.read()
        if d[:8] != b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1':
            raise ValueError('%s nie jest plikiem OLE (binarny PcbDoc)' % path)
        self.ss = 1 << struct.unpack_from('<H', d, 30)[0]
        self.mss = 1 << struct.unpack_from('<H', d, 32)[0]
        nfat, dirstart = struct.unpack_from('<II', d, 44)
        self.cutoff, mfstart, nmf, difstart, ndif = struct.unpack_from('<IIIII', d, 56)
        difat = list(struct.unpack_from('<109I', d, 76))
        s = difstart
        while s < self.END and ndif:
            arr = struct.unpack_from('<%dI' % (self.ss // 4), d, self._off(s))
            difat += arr[:-1]
            s = arr[-1]
            ndif -= 1
        self.fat = []
        for sec in difat[:nfat]:
            self.fat += struct.unpack_from('<%dI' % (self.ss // 4), d, self._off(sec))
        dirdata = self._chain(dirstart)
        self.entries = []
        for i in range(len(dirdata) // 128):
            e = dirdata[i * 128:(i + 1) * 128]
            nl = struct.unpack_from('<H', e, 64)[0]
            l, r, c = struct.unpack_from('<III', e, 68)
            start, size = struct.unpack_from('<II', e, 116)
            self.entries.append(dict(name=e[:max(nl - 2, 0)].decode('utf-16-le', 'replace'),
                                     type=e[66], left=l, right=r, child=c, start=start, size=size))
        root = self.entries[0]
        self.ministream = self._chain(root['start'])[:root['size']] if root['start'] < self.END else b''
        self.minifat = []
        if nmf:
            mf = self._chain(mfstart)
            self.minifat = list(struct.unpack_from('<%dI' % (len(mf) // 4), mf))
        self.paths = {}
        stack = [(root['child'], '')]
        while stack:
            i, p = stack.pop()
            if i == 0xFFFFFFFF or i >= len(self.entries):
                continue
            e = self.entries[i]
            stack += [(e['left'], p), (e['right'], p)]
            if e['type'] == 2:
                self.paths[p + e['name']] = e
            elif e['type'] == 1:
                stack.append((e['child'], p + e['name'] + '/'))

    def _off(self, sec):
        return (sec + 1) * self.ss

    def _chain(self, s):
        out, n = bytearray(), 0
        while s < self.END and n <= len(self.fat):
            o = self._off(s)
            out += self.d[o:o + self.ss]
            s = self.fat[s]
            n += 1
        return bytes(out)

    def read(self, path):
        e = self.paths.get(path)
        if e is None:
            return b''
        if e['size'] < self.cutoff:
            out, s = bytearray(), e['start']
            while s < self.END and len(out) < e['size']:
                o = s * self.mss
                out += self.ministream[o:o + self.mss]
                s = self.minifat[s]
            return bytes(out[:e['size']])
        return self._chain(e['start'])[:e['size']]


# --------------------------------------------------------------------------
# Parsowanie strumieni PcbDoc
# --------------------------------------------------------------------------
def text_records(data):
    """Rekordy tekstowe: [uint32 dlugosc]|KLUCZ=WARTOSC|..."""
    o = 0
    while o + 4 <= len(data):
        n = struct.unpack_from('<I', data, o)[0]
        raw = data[o + 4:o + 4 + n].rstrip(b'\x00')
        o += 4 + n
        try:
            t = raw.decode('utf-8')
        except UnicodeDecodeError:
            t = raw.decode('cp1250', 'replace')
        kv = {}
        for part in t.split('|'):
            if '=' in part:
                k, v = part.split('=', 1)
                kv[k.strip().upper()] = v.strip()
        yield kv


def binary_records(data, nsub):
    """Rekordy binarne: [typ uint8] + nsub * ([uint32 dlugosc] dane)."""
    o = 0
    while o < len(data):
        typ = data[o]
        o += 1
        subs = []
        for _ in range(nsub):
            if o + 4 > len(data):
                return
            n = struct.unpack_from('<I', data, o)[0]
            subs.append(data[o + 4:o + 4 + n])
            o += 4 + n
        yield typ, subs


def pstr(b):
    """String Pascala: uint8 dlugosc + znaki."""
    if not b:
        return ''
    raw = b[1:1 + b[0]]
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp1250', 'replace')


def to_mm(v, default=0.0):
    if v is None or v == '':
        return default
    m = re.match(r'\s*([-+0-9.eE]+)\s*(mil|mm)?', v)
    if not m:
        return default
    x = float(m.group(1))
    return x if m.group(2) == 'mm' else x * MIL2MM


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def r3(x):
    return round(x, 3)


def rot(px, py, a_deg):
    a = math.radians(a_deg)
    c, s = math.cos(a), math.sin(a)
    return px * c - py * s, px * s + py * c


def arc_points(cx, cy, r, sa, ea, step_deg=5.0):
    """Punkty luku CCW (uklad Y w gore) od sa do ea [stopnie]."""
    while ea <= sa:
        ea += 360.0
    n = max(2, int(math.ceil((ea - sa) / step_deg)) + 1)
    return [(cx + r * math.cos(math.radians(sa + (ea - sa) * i / (n - 1))),
             cy + r * math.sin(math.radians(sa + (ea - sa) * i / (n - 1)))) for i in range(n)]


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s)]


def parse_pcbdoc(path):
    cf = CompoundFile(path)

    # ---- komponenty (kolejnosc = indeks uzywany w padach/sciezkach/tekstach)
    comps = []
    for kv in text_records(cf.read('Components6/Data')):
        comps.append(dict(
            ref=kv.get('SOURCEDESIGNATOR', '') or '?',
            x=to_mm(kv.get('X')), y=to_mm(kv.get('Y')),
            rot=to_float(kv.get('ROTATION')),
            side='B' if kv.get('LAYER', 'TOP').upper() == 'BOTTOM' else 'F',
            fp=kv.get('PATTERN', ''),
            lib=kv.get('SOURCELIBREFERENCE', ''),
            desc=kv.get('SOURCEDESCRIPTION', '') or kv.get('FOOTPRINTDESCRIPTION', ''),
            sref=kv.get('SOURCEDESIGNATOR', ''), uid=kv.get('SOURCEUNIQUEID', ''),
            val='', pts=[]))
    if not comps:
        if cf.read('EmbeddedBoards6/Data'):
            raise ValueError('%s to panel (Embedded Boards) bez wlasnych komponentow - '
                             'uruchom skrypt na pojedynczej plytce.' % os.path.basename(path))
        raise ValueError('Nie znaleziono komponentow w %s' % path)

    def comp_of(idx):
        return comps[idx] if idx != 0xFFFF and idx < len(comps) else None

    # ---- teksty: Comment (wartosc) komponentu
    for typ, (s1, s2) in binary_records(cf.read('Texts6/Data'), 2):
        if len(s1) < 42:
            continue
        c = comp_of(struct.unpack_from('<H', s1, 7)[0])
        if c is None:
            continue
        if s1[40]:    # isComment
            c['val'] = pstr(s2)
        elif s1[41]:  # isDesignator - desygnator na PCB (np. C1_U_PS2 w kanalach)
            t = pstr(s2)
            # tekst z kodami sterujacymi = odwolanie do WideStrings6 - wtedy zostaje SOURCEDESIGNATOR
            if t and not t.startswith('.') and t.isprintable():
                c['pcbref'] = t
    for c in comps:
        if c.get('pcbref'):
            c['ref'] = c['pcbref']

    # ---- pady
    pads = []
    for typ, subs in binary_records(cf.read('Pads6/Data'), 6):
        s5 = subs[4]
        if len(s5) < 110:
            continue
        name = pstr(subs[0])
        layer = s5[0]
        cidx = struct.unpack_from('<H', s5, 7)[0]
        x, y, tw, th, mw, mh, bw, bh, hole = struct.unpack_from('<9i', s5, 13)
        tshape, bshape = s5[49], s5[51]
        direction = struct.unpack_from('<d', s5, 52)[0]
        shape, w, h = tshape, tw, th
        if layer == L_BOTTOM:
            shape, w, h = bshape, bw, bh
        rr = 0
        s6 = subs[5]
        if len(s6) >= 596:  # rozszerzone ksztalty (np. rounded rectangle)
            alt = s6[532]
            if alt == 9:
                shape, rr = 9, s6[564]
        side = 'F' if layer == L_TOP else 'B' if layer == L_BOTTOM else 'FB'
        px, py = x * IU2MM, y * IU2MM
        pw, ph = w * IU2MM, h * IU2MM
        hole_mm = max(hole * IU2MM, 0.0)
        if pw <= 0 or ph <= 0:  # otwor bez miedzi (NPTH) - rysuj sam otwor
            pw = ph = hole_mm
        c = comp_of(cidx)
        pads.append(dict(c=-1 if c is None else cidx, x=r3(px), y=r3(-py), w=r3(pw), h=r3(ph),
                         r=r3(-direction), s=shape, rr=rr, l=side, d=r3(hole_mm),
                         p1=1 if name in ('1', 'A1') else 0))
        if c is not None:
            for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                dx, dy = rot(sx * pw / 2, sy * ph / 2, direction)
                c['pts'].append((px + dx, py + dy))

    # ---- sciezki (silkscreen + miedz)
    silk = {'F': [], 'B': []}
    copper = {'F': [], 'B': []}
    for typ, (s,) in binary_records(cf.read('Tracks6/Data'), 1):
        if len(s) < 33:
            continue
        layer = s[0]
        cidx = struct.unpack_from('<H', s, 7)[0]
        x1, y1, x2, y2, w = struct.unpack_from('<5i', s, 13)
        x1, y1, x2, y2, w = (v * IU2MM for v in (x1, y1, x2, y2, w))
        item = ['l', r3(x1), r3(-y1), r3(x2), r3(-y2), r3(w)]
        if layer in (L_TOP_OVERLAY, L_BOTTOM_OVERLAY):
            silk['F' if layer == L_TOP_OVERLAY else 'B'].append(item)
            c = comp_of(cidx)
            if c is not None:
                c['pts'] += [(x1, y1), (x2, y2)]
        elif layer in (L_TOP, L_BOTTOM) and cidx == 0xFFFF:
            copper['F' if layer == L_TOP else 'B'].append(item)

    for typ, (s,) in binary_records(cf.read('Arcs6/Data'), 1):
        if len(s) < 45:
            continue
        layer = s[0]
        cidx = struct.unpack_from('<H', s, 7)[0]
        cx, cy, r = struct.unpack_from('<3i', s, 13)
        sa, ea = struct.unpack_from('<2d', s, 25)
        w = struct.unpack_from('<i', s, 41)[0]
        cx, cy, r, w = cx * IU2MM, cy * IU2MM, r * IU2MM, w * IU2MM
        # W ukladzie ekranu (Y w dol) luk CCW sa->ea to luk "anticlockwise" od -sa do -ea
        item = ['a', r3(cx), r3(-cy), r3(r), round(-math.radians(sa), 5), round(-math.radians(ea), 5), r3(w)]
        if layer in (L_TOP_OVERLAY, L_BOTTOM_OVERLAY):
            silk['F' if layer == L_TOP_OVERLAY else 'B'].append(item)
            c = comp_of(cidx)
            if c is not None:
                c['pts'] += arc_points(cx, cy, r, sa, ea, 30)
        elif layer in (L_TOP, L_BOTTOM) and cidx == 0xFFFF:
            copper['F' if layer == L_TOP else 'B'].append(item)

    # ---- obrys plytki
    outline = []
    board = next(text_records(cf.read('Board6/Data')), {})
    idx = 0
    verts = []
    while 'VX%d' % idx in board:
        verts.append(dict(x=to_mm(board.get('VX%d' % idx)), y=to_mm(board.get('VY%d' % idx)),
                          kind=board.get('KIND%d' % idx, '0'),
                          cx=to_mm(board.get('CX%d' % idx)), cy=to_mm(board.get('CY%d' % idx)),
                          r=to_mm(board.get('R%d' % idx)),
                          sa=to_float(board.get('SA%d' % idx)), ea=to_float(board.get('EA%d' % idx))))
        idx += 1
    for i, v in enumerate(verts):
        if v['kind'] == '1' and v['r'] > 0:
            outline += arc_points(v['cx'], v['cy'], v['r'], v['sa'], v['ea'])
        else:
            outline.append((v['x'], v['y']))
    if len(outline) < 3:  # brak obrysu -> prostokat wokol komponentow
        xs = [c['x'] for c in comps] + [p['x'] for p in pads]
        ys = [c['y'] for c in comps] + [-p['y'] for p in pads]
        m = 3
        outline = [(min(xs) - m, min(ys) - m), (max(xs) + m, min(ys) - m),
                   (max(xs) + m, max(ys) + m), (min(xs) - m, max(ys) + m)]
    outline = [[r3(x), r3(-y)] for x, y in outline]
    bx = [p[0] for p in outline]
    by = [p[1] for p in outline]

    # ---- obrys (bbox) komponentu w jego lokalnym ukladzie
    out_comps = []
    for c in comps:
        a = -c['rot']  # kat w ukladzie ekranu (Y w dol)
        loc = []
        for px, py in c['pts']:
            # punkt w ukladzie ekranu, odwrocony obrot wokol srodka komponentu
            loc.append(rot(px - c['x'], -(py - c['y']), -a))
        if loc:
            xs = [p[0] for p in loc]
            ys = [p[1] for p in loc]
            bb = [min(xs), min(ys), max(xs), max(ys)]
        else:
            bb = [-0.5, -0.5, 0.5, 0.5]
        if bb[2] - bb[0] < 0.3:
            bb[0] -= 0.15; bb[2] += 0.15
        if bb[3] - bb[1] < 0.3:
            bb[1] -= 0.15; bb[3] += 0.15
        out_comps.append(dict(ref=c['ref'], val=c['val'] or c['lib'], fp=c['fp'], desc=c['desc'],
                              lib=c['lib'], side=c['side'], x=r3(c['x']), y=r3(-c['y']), a=r3(a),
                              bb=[r3(v) for v in bb]))

    # Grupowanie BOM odbywa sie w przegladarce, bo zalezy od wybranego wariantu.
    meta = [dict(sref=c['sref'], uid=c['uid']) for c in comps]
    return dict(comps=out_comps, pads=pads, silk=silk, copper=copper,
                board=dict(outline=outline, bbox=[min(bx), min(by), max(bx), max(by)],
                           view=view_bbox(bx, by, out_comps, pads))), meta


def view_bbox(bx, by, comps, pads):
    """Obszar widoku: plytka + wszystkie elementy (takze lezace poza obrysem)."""
    xs, ys = list(bx), list(by)
    for p in pads:
        xs.append(p['x']); ys.append(p['y'])
    for c in comps:
        r = math.hypot(max(abs(c['bb'][0]), abs(c['bb'][2])), max(abs(c['bb'][1]), abs(c['bb'][3])))
        xs += [c['x'] - r, c['x'] + r]
        ys += [c['y'] - r, c['y'] + r]
    return [r3(min(xs)), r3(min(ys)), r3(max(xs)), r3(max(ys))]


# --------------------------------------------------------------------------
# Warianty projektu (.PrjPcb, sekcje [ProjectVariantN])
# --------------------------------------------------------------------------
def read_ini_sections(path):
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'cp1250'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sections, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('[') and line.endswith(']'):
            cur = (line[1:-1], {})
            sections.append(cur)
        elif cur is not None and '=' in line:
            k, v = line.split('=', 1)
            cur[1][k.strip()] = v
    return sections


def pipe_kv(s):
    """'A=1|B=2|...' -> dict (pierwsze wystapienie klucza wygrywa)."""
    kv = {}
    for part in s.split('|'):
        if '=' in part:
            k, v = part.split('=', 1)
            kv.setdefault(k.strip().upper(), v.strip())
    return kv


def find_project(pcb_path):
    """Zwraca .PrjPcb z folderu PCB, ktory zawiera ten .PcbDoc (DocumentPath=...).

    Projekt, ktory nie odwoluje sie do danego PCB (np. stara kopia old.PcbDoc
    lub plik z innego projektu), jest pomijany - jego warianty by nie pasowaly.
    """
    folder = os.path.dirname(pcb_path)
    name = os.path.basename(pcb_path).lower()
    candidates = sorted(glob.glob(os.path.join(folder, '*.PrjPcb')))
    for prj in candidates:
        for sec_name, sec in read_ini_sections(prj):
            doc = sec.get('DocumentPath', '').replace('\\', '/')
            if re.match(r'Document\d+$', sec_name, re.I) and '/' not in doc and doc.lower() == name:
                return prj
    if candidates:
        print('Uwaga: zaden plik .PrjPcb w folderze nie zawiera %s - warianty pominiete '
              '(mozna wskazac projekt opcja -p).' % os.path.basename(pcb_path))
    return None


def parse_variants(prj_path, comps, meta):
    """Zwraca liste wariantow: {name, ch: {indeks_komponentu: {dnp|val|lib|desc}}}.

    Variation:  Kind=1 -> nie montowany (Not Fitted), Kind=2 -> zamiennik (Alternate Part)
    ParamVariation: zmiana parametrow, np. Comment (wartosc) lub Description.
    """
    if not prj_path or not os.path.isfile(prj_path):
        return []
    by_ref = {c['ref'].upper(): i for i, c in enumerate(comps)}
    by_sref, by_uid = {}, {}
    for i, m in enumerate(meta):
        by_sref.setdefault(m['sref'].upper(), []).append(i)
        if m['uid']:
            by_uid.setdefault(m['uid'].upper(), []).append(i)
            by_uid.setdefault(m['uid'].upper().rsplit('\\', 1)[-1], []).append(i)

    def find(kv):
        d = kv.get('DESIGNATOR', '').upper()
        if d in by_ref:
            return [by_ref[d]]
        uid = kv.get('UNIQUEID', '').upper()
        for key in (uid, uid.rsplit('\\', 1)[-1]):
            if key and key in by_uid:
                return sorted(set(by_uid[key]))
        return by_sref.get(d, [])

    variants = []
    for name, sec in read_ini_sections(prj_path):
        if not re.match(r'ProjectVariant\d+$', name, re.I):
            continue
        ch = {}
        unmatched = 0
        n = int(sec.get('VariationCount', '0') or 0)
        for i in range(1, n + 1):
            line = sec.get('Variation%d' % i, '')
            kv = pipe_kv(line)
            idxs = find(kv)
            unmatched += not idxs
            kind = kv.get('KIND', '0')
            # pola zamiennika sa zapisane po "AlternatePart=" w tej samej linii
            alt = pipe_kv(line.split('AlternatePart=', 1)[1]) if 'AlternatePart=' in line else {}
            for ci in idxs:
                if kind == '1':
                    ch.setdefault(ci, {})['dnp'] = 1
                elif kind == '2':
                    e = ch.setdefault(ci, {})
                    if alt.get('LIBREFERENCE'):
                        e['lib'] = alt['LIBREFERENCE']
                        e.setdefault('val', alt['LIBREFERENCE'])
                    if alt.get('DESCRIPTION'):
                        e['desc'] = alt['DESCRIPTION']
        n = int(sec.get('ParamVariationCount', '0') or 0)
        for i in range(1, n + 1):
            kv = pipe_kv(sec.get('ParamVariation%d' % i, ''))
            idxs = find(kv)
            unmatched += not idxs
            for j in range(1, int(kv.get('PARAMETERCOUNT', '0') or 0) + 1):
                pname = kv.get('PARAMETERNAME%d' % j, '').upper()
                pval = kv.get('VARIANTVALUE%d' % j, '')
                for ci in idxs:
                    if pname == 'COMMENT':
                        ch.setdefault(ci, {})['val'] = pval
                    elif pname == 'DESCRIPTION':
                        ch.setdefault(ci, {})['desc'] = pval
        vname = sec.get('Description', '').strip() or name
        variants.append(dict(name=vname, ch={str(k): v for k, v in ch.items()}))
        dnp = sum(1 for v in ch.values() if v.get('dnp'))
        print('Wariant "%s": nie montowane %d, zmienione %d%s' % (
            vname, dnp, len(ch) - dnp, ', NIEDOPASOWANE wpisy: %d' % unmatched if unmatched else ''))
    return variants


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ - iBOM</title>
<style>
:root{--bg:#f4f5f7;--panel:#fff;--panel2:#fafbfc;--line:#dfe2e6;--line2:#eef0f2;--text:#1d2329;--muted:#6b7480;
  --hov:#fff6e8;--selrow:#ffe9c7;--refhov:#ffd9a3;--acc:#ff9f1a;--sel:#e5372e;--btn:#fff;--btnon:#1d2329;--btnontext:#fff;
  --cbg:#e9ecef;--cboard:#2f6b4c;--cedge:#b89a2a;--csilk:#ffffff;--cpad:#c9b98f;--cpad1:#e0a35a;--cpadother:rgba(120,110,90,.25);
  --chole:#e9ecef;--cref:rgba(255,255,255,.85);--ccu:rgba(200,140,60,.45);--tagbg:rgba(0,0,0,.45);--sep:#c9ced4}
[data-theme=dark]{--bg:#121417;--panel:#1b1e22;--panel2:#20242a;--line:#2e333a;--line2:#262a30;--text:#e3e7eb;--muted:#8d96a0;
  --hov:#2b2518;--selrow:#3b2e14;--refhov:#5a4520;--btn:#22262b;--btnon:#e3e7eb;--btnontext:#121417;
  --cbg:#0d0f11;--cboard:#0f3d2a;--cedge:#e8d36b;--csilk:#e9edf0;--cpad:#b8b0a0;--cpad1:#d9a86c;--cpadother:rgba(184,176,160,.22);
  --chole:#0d0f11;--cref:rgba(255,255,255,.75);--ccu:rgba(200,140,60,.35);--tagbg:rgba(0,0,0,.45);--sep:#333}
*{box-sizing:border-box}
html,body{margin:0;height:100%;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--text);background:var(--bg)}
#app{display:flex;flex-direction:column;height:100%}
header{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;padding:8px 14px;background:var(--panel);border-bottom:1px solid var(--line)}
header h1{font-size:15px;margin:0;font-weight:600}
header .meta{color:var(--muted);font-size:12px}
header .spacer{flex:1}
.btns{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.btns button{border:0;background:var(--btn);color:var(--text);padding:5px 10px;cursor:pointer;font:inherit}
.btns button+button{border-left:1px solid var(--line)}
.btns button.on{background:var(--btnon);color:var(--btnontext)}
button.plain,select{border:1px solid var(--line);background:var(--btn);color:var(--text);border-radius:6px;padding:5px 9px;cursor:pointer;font:inherit}
label.chk{display:inline-flex;align-items:center;gap:4px;color:var(--muted);cursor:pointer;user-select:none}
label.lbl{color:var(--muted);display:inline-flex;align-items:center;gap:6px}
input[type=search]{border:1px solid var(--line);background:var(--btn);color:var(--text);border-radius:6px;padding:5px 9px;font:inherit;width:210px}
main{flex:1;display:flex;min-height:0}
#bompane{width:48%;min-width:280px;overflow:auto;background:var(--panel)}
#split{width:6px;cursor:col-resize;background:var(--bg);border-left:1px solid var(--line)}
#split:hover{background:var(--sep)}
#boards{flex:1;display:flex;flex-direction:column;min-width:0}
.cwrap{flex:1;position:relative;min-height:0;background:var(--cbg)}
.cwrap+.cwrap{border-top:2px solid var(--line)}
.cwrap canvas{position:absolute;inset:0;width:100%;height:100%;cursor:grab}
.cwrap canvas.drag{cursor:grabbing}
.cwrap .tag{position:absolute;left:8px;top:6px;color:#e6eaee;font-size:11px;letter-spacing:.04em;text-transform:uppercase;pointer-events:none;background:var(--tagbg);padding:2px 6px;border-radius:4px}
table{border-collapse:collapse;width:100%}
thead th{position:sticky;top:0;background:var(--panel2);border-bottom:1px solid var(--line);text-align:left;padding:6px 8px;font-weight:600;font-size:12px;color:var(--muted);z-index:1;white-space:nowrap}
tbody td{padding:5px 8px;border-bottom:1px solid var(--line2);vertical-align:top}
tbody tr{cursor:pointer}
tbody tr:hover{background:var(--hov)}
tbody tr.sel{background:var(--selrow)}
tbody tr.placed td:not(.c-chk){color:var(--muted);text-decoration:line-through;opacity:.7}
tbody tr.dnp td:not(.c-chk){color:var(--muted);font-style:italic}
td.c-num,td.c-qty{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.c-val{font-weight:600}
td.c-ref1{font-family:ui-monospace,Consolas,monospace;font-weight:600;white-space:nowrap}
td.c-fp,td.c-desc,td.c-side{color:var(--muted);font-size:12px;word-break:break-word}
td.c-fp{min-width:120px;max-width:170px}
td.c-desc{min-width:160px;max-width:240px}
td.c-refs{min-width:180px}
.badge{display:inline-block;font-size:10px;font-weight:700;font-style:normal;padding:0 5px;border-radius:3px;margin-left:6px;vertical-align:1px}
.badge.dnp{background:#7a7f87;color:#fff}
.badge.var{background:#3a7bd5;color:#fff}
.ref{display:inline-block;padding:0 4px;margin:1px 1px;border-radius:3px;font-family:ui-monospace,Consolas,monospace;font-size:12px}
.ref:hover{background:var(--refhov)}
.ref.on{background:var(--sel);color:#fff}
.ref.b{border-bottom:2px dotted var(--muted)}
.ref.pl{text-decoration:line-through;opacity:.6}
.ref.match{outline:1px solid var(--sel)}
.legend{color:var(--muted);font-size:11px;padding:8px 10px}
#tip{position:fixed;pointer-events:none;background:rgba(20,22,25,.94);color:#fff;padding:5px 8px;border-radius:5px;font-size:12px;display:none;z-index:10;max-width:340px}
#tip b{color:var(--acc)}
</style>
</head>
<body>
<div id="app">
<header>
  <h1>__TITLE__</h1>
  <span class="meta" id="meta"></span>
  <span class="spacer"></span>
  <span class="btns" id="langbtns"><button data-l="pl">PL</button><button data-l="en">EN</button></span>
  <button class="plain" id="theme"></button>
</header>
<header>
  <input type="search" id="q">
  <span class="btns" id="modebtns"><button data-m="group" data-t="mGroup"></button><button data-m="single" data-t="mSingle"></button></span>
  <label class="lbl" id="varwrap"><span data-t="variant"></span><select id="variant"></select></label>
  <span class="btns" id="sidebtns"><button data-s="F" data-t="top"></button><button data-s="FB" data-t="both"></button><button data-s="B" data-t="bottom"></button></span>
  <label class="chk"><input type="checkbox" id="optSilk" checked><span data-t="silk"></span></label>
  <label class="chk"><input type="checkbox" id="optCu"><span data-t="tracks"></span></label>
  <label class="chk"><input type="checkbox" id="optRef" checked><span data-t="refs"></span></label>
  <label class="chk" id="ringsLbl"><input type="checkbox" id="optRings" checked><span data-t="rings"></span></label>
  <label class="chk"><input type="checkbox" id="optPlaced" checked><span data-t="showPlaced"></span></label>
  <label class="chk"><input type="checkbox" id="optDnp" checked><span data-t="showDnp"></span></label>
  <button class="plain" id="reset" data-t="fit"></button>
  <button class="plain" id="expHtml" data-t="expHtml"></button>
  <button class="plain" id="expCsv" data-t="expCsv"></button>
</header>
<main>
  <div id="bompane">
    <table><thead id="th"></thead><tbody id="tb"></tbody></table>
    <div class="legend" data-t="legend"></div>
  </div>
  <div id="split"></div>
  <div id="boards">
    <div class="cwrap" id="wF"><canvas id="cF"></canvas><span class="tag" data-t="tagTop"></span></div>
    <div class="cwrap" id="wB"><canvas id="cB"></canvas><span class="tag" data-t="tagBottom"></span></div>
  </div>
</main>
</div>
<div id="tip"></div>
<script>
const DATA = __DATA__;
const I18N = {
 pl:{search:'Szukaj (wartość, footprint, R12…)', mGroup:'Zbiorczo', mSingle:'Pojedynczo', variant:'Wariant', noVariant:'[Bez wariantu]',
   top:'Góra', both:'Góra + Dół', bottom:'Dół', silk:'Silkscreen', tracks:'Ścieżki', refs:'Desygnatory', expHtml:'⤓ Raport (EN)', expCsv:'⤓ CSV (EN)',
   expTitle:'Pobierz raport montażu po angielsku: zamontowane / niezamontowane / DNP', rings:'Kółka', ringsTitle:'Okręgi wokół podświetlonych elementów', showPlaced:'Pokaż zamontowane',
   showDnp:'Pokaż DNP', fit:'Dopasuj', fitTitle:'Dopasuj widok (klawisz 0)', themeDark:'☾ Ciemny', themeLight:'☀ Jasny',
   hPlaced:'Zamontowane', hQty:'Ilość', hVal:'Wartość', hFp:'Footprint', hDesc:'Opis', hRefs:'Desygnatory', hRef:'Desygnator', hSide:'Strona',
   sideF:'Góra', sideB:'Dół', tagTop:'Góra (TOP)', tagBottom:'Dół (BOTTOM) – widok lustrzany',
   comps:'elementów', lines:'pozycji BOM', dnpN:'DNP', generated:'wygenerowano', qtyInGroup:'Ilość tej wartości', dnpTitle:'Nie montować w tym wariancie',
   varTitle:'Zmienione przez wariant',
   legend:'Zbiorczo: najedź / kliknij wiersz – podświetlenie wszystkich elementów o tej wartości; kliknij desygnator – zaznaczenie pojedynczego elementu (czerwony). '+
     'Pojedynczo: każdy element w osobnym wierszu – wybrany na czerwono, pozostałe o tej samej wartości na pomarańczowo. '+
     'Strzałki ↑/↓ – poprzedni/następny wiersz, spacja – oznacz jako zamontowane, Esc – odznacz, 0 – dopasuj widok. Kółko myszy – zoom, przeciąganie – przesuwanie. '+
     'Kropkowane podkreślenie = element na dolnej stronie. DNP = nie montować (wariant).'},
 en:{search:'Search (value, footprint, R12…)', mGroup:'Grouped', mSingle:'Individual', variant:'Variant', noVariant:'[No variations]',
   top:'Top', both:'Top + Bottom', bottom:'Bottom', silk:'Silkscreen', tracks:'Tracks', refs:'Designators', expHtml:'⤓ Report', expCsv:'⤓ CSV',
   expTitle:'Download assembly report: placed / not placed / DNP', rings:'Circles', ringsTitle:'Circles around highlighted parts', showPlaced:'Show placed',
   showDnp:'Show DNP', fit:'Fit', fitTitle:'Fit view (key 0)', themeDark:'☾ Dark', themeLight:'☀ Light',
   hPlaced:'Placed', hQty:'Qty', hVal:'Value', hFp:'Footprint', hDesc:'Description', hRefs:'Designators', hRef:'Designator', hSide:'Side',
   sideF:'Top', sideB:'Bottom', tagTop:'Top', tagBottom:'Bottom – mirrored view',
   comps:'components', lines:'BOM lines', dnpN:'DNP', generated:'generated', qtyInGroup:'Qty of this value', dnpTitle:'Do not populate in this variant',
   varTitle:'Changed by variant',
   legend:'Grouped: hover / click a row to highlight every part with that value; click a designator to pick a single part (red). '+
     'Individual: one row per part – the selected one is red, the others with the same value orange. '+
     'Arrows ↑/↓ – previous/next row, Space – mark as placed, Esc – clear selection, 0 – fit view. Mouse wheel – zoom, drag – pan. '+
     'Dotted underline = part on the bottom side. DNP = do not populate (variant).'}
};
const LS = k => 'ibom:' + DATA.file + ':' + k;
const lsGet = (k, d) => { try { const v = localStorage.getItem(LS(k)); return v===null ? d : JSON.parse(v); } catch(e){ return d; } };
const lsSet = (k, v) => { try { localStorage.setItem(LS(k), JSON.stringify(v)); } catch(e){} };
const S = {
  lang: lsGet('lang', (navigator.language||'').toLowerCase().startsWith('pl') ? 'pl' : 'en'),
  theme: lsGet('theme', matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'),
  mode: lsGet('mode', 'group'), variant: lsGet('variant', 0), side:'FB',
  sel:{g:-1,c:-1}, hov:{g:-1,c:-1}, hoverComp:-1, query:'',
  silk:true, cu:false, refs:true, rings: lsGet('rings', true), showPlaced:true, showDnp:true, placed:new Set(lsGet('placed', []))
};
if(!(S.variant>=0 && S.variant<=DATA.variants.length)) S.variant = 0;
const t = k => (I18N[S.lang]||I18N.en)[k] || k;
const esc = s => String(s).replace(/[&<>"]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const natCmp = (a,b) => String(a).localeCompare(String(b), undefined, {numeric:true, sensitivity:'base'});
const padsBy = {F:[], B:[]};
DATA.pads.forEach(p=>{ if(p.l.includes('F')) padsBy.F.push(p); if(p.l.includes('B')) padsBy.B.push(p); });
const N = DATA.comps.length;

// ---------------------------------------------------------------- wariant -> efektywne dane + grupy
let EFF = [], GROUPS = [], compGroup = new Int32Array(N);
function applyVariant(){
  const ch = S.variant>0 ? DATA.variants[S.variant-1].ch : {};
  EFF = DATA.comps.map((c,ci)=>{ const v = ch[ci] || {};
    return {val: v.val ?? c.val, fp:c.fp, lib: v.lib ?? c.lib, desc: v.desc ?? c.desc, dnp: !!v.dnp, changed: !!(v.val||v.lib||v.desc)}; });
  const map = new Map();
  EFF.forEach((e,ci)=>{ const k = (e.dnp?'1':'0')+'\u0001'+e.val+'\u0001'+e.fp;
    if(!map.has(k)) map.set(k, {val:e.val, fp:e.fp, desc:e.desc, lib:e.lib, dnp:e.dnp, refs:[]});
    map.get(k).refs.push(ci); });
  GROUPS = [...map.values()];
  GROUPS.forEach(g=>{ g.refs.sort((a,b)=>natCmp(DATA.comps[a].ref, DATA.comps[b].ref));
    g.changed = g.refs.some(ci=>EFF[ci].changed); });
  const prefix = g => (DATA.comps[g.refs[0]].ref.match(/^[A-Za-z_]*/)[0]||'').toUpperCase();
  GROUPS.sort((a,b)=> (a.dnp-b.dnp) || natCmp(prefix(a),prefix(b)) || natCmp(a.val,b.val) || natCmp(DATA.comps[a.refs[0]].ref, DATA.comps[b.refs[0]].ref));
  GROUPS.forEach((g,gi)=>g.refs.forEach(ci=>compGroup[ci]=gi));
  S.sel={g:-1,c:-1}; S.hov={g:-1,c:-1};
}
const isPlaced = ci => S.placed.has(DATA.comps[ci].ref);
const groupPlaced = g => g.refs.every(isPlaced);
function savePlaced(){ lsSet('placed', [...S.placed]); }
function togglePlacedRefs(cis){
  const all = cis.every(isPlaced);
  cis.forEach(ci=> all ? S.placed.delete(DATA.comps[ci].ref) : S.placed.add(DATA.comps[ci].ref));
  savePlaced(); buildTable(); redraw();
}

// ---------------------------------------------------------------- tabela
const tb = document.getElementById('tb'), th = document.getElementById('th');
let rows = [];
function visibleOnSide(ci){ return S.side==='FB' || DATA.comps[ci].side===S.side; }
function matches(q, hay){ return !q || q.split(/\s+/).every(w=>hay.includes(w)); }
function buildTable(){
  const q = S.query.trim().toLowerCase();
  rows = [];
  let html = '', n = 0;
  if(S.mode==='group'){
    th.innerHTML = '<tr><th title="'+t('hPlaced')+'">✓</th><th>#</th><th>'+t('hQty')+'</th><th>'+t('hVal')+'</th><th>'+t('hFp')+'</th><th>'+t('hDesc')+'</th><th>'+t('hRefs')+'</th></tr>';
    GROUPS.forEach((g,gi)=>{
      const refs = g.refs.filter(visibleOnSide);
      if(!refs.length || (g.dnp && !S.showDnp)) return;
      const placed = !g.dnp && refs.every(isPlaced);
      if(placed && !S.showPlaced) return;
      if(!matches(q, (g.val+' '+g.fp+' '+g.desc+' '+g.lib+' '+refs.map(ci=>DATA.comps[ci].ref).join(' ')).toLowerCase())) return;
      n++;
      const cls = (placed?'placed ':'')+(g.dnp?'dnp ':'')+(gi===S.sel.g?'sel':'');
      html += '<tr class="'+cls+'" data-g="'+gi+'"><td class="c-chk">'+(g.dnp?'':'<input type="checkbox"'+(placed?' checked':'')+'>')+'</td>'+
        '<td class="c-num">'+n+'</td><td class="c-qty">'+refs.length+'</td>'+
        '<td class="c-val">'+esc(g.val)+(g.dnp?'<span class="badge dnp" title="'+t('dnpTitle')+'">DNP</span>':'')+
          (g.changed?'<span class="badge var" title="'+t('varTitle')+'">VAR</span>':'')+'</td>'+
        '<td class="c-fp">'+esc(g.fp)+'</td><td class="c-desc">'+esc(g.desc)+'</td><td class="c-refs">'+
        refs.map(ci=>{ const c=DATA.comps[ci];
          const cl='ref'+(c.side==='B'?' b':'')+(ci===S.sel.c?' on':'')+(isPlaced(ci)?' pl':'')+(q && c.ref.toLowerCase()===q?' match':'');
          return '<span class="'+cl+'" data-c="'+ci+'">'+esc(c.ref)+'</span>'; }).join('')+'</td></tr>';
    });
  } else {
    th.innerHTML = '<tr><th title="'+t('hPlaced')+'">✓</th><th>#</th><th>'+t('hRef')+'</th><th>'+t('hVal')+'</th><th>'+t('hFp')+'</th><th>'+t('hDesc')+'</th><th>'+t('hSide')+'</th></tr>';
    GROUPS.forEach((g,gi)=>{
      if(g.dnp && !S.showDnp) return;
      g.refs.forEach(ci=>{
        if(!visibleOnSide(ci)) return;
        const c = DATA.comps[ci], e = EFF[ci], placed = !e.dnp && isPlaced(ci);
        if(placed && !S.showPlaced) return;
        if(!matches(q, (c.ref+' '+e.val+' '+e.fp+' '+e.desc+' '+e.lib).toLowerCase())) return;
        n++;
        const cls = (placed?'placed ':'')+(e.dnp?'dnp ':'')+(ci===S.sel.c?'sel':'');
        html += '<tr class="'+cls+'" data-g="'+gi+'" data-c="'+ci+'"><td class="c-chk">'+(e.dnp?'':'<input type="checkbox"'+(placed?' checked':'')+'>')+'</td>'+
          '<td class="c-num">'+n+'</td><td class="c-ref1">'+esc(c.ref)+'</td>'+
          '<td class="c-val">'+esc(e.val)+(e.dnp?'<span class="badge dnp" title="'+t('dnpTitle')+'">DNP</span>':'')+
            (e.changed?'<span class="badge var" title="'+t('varTitle')+'">VAR</span>':'')+'</td>'+
          '<td class="c-fp">'+esc(e.fp)+'</td><td class="c-desc">'+esc(e.desc)+'</td><td class="c-side">'+t(c.side==='B'?'sideB':'sideF')+'</td></tr>';
      });
    });
  }
  tb.innerHTML = html;
  rows = [...tb.children];
  updateMeta();
}
function rowTarget(tr){ return {g:+tr.dataset.g, c: tr.dataset.c!==undefined ? +tr.dataset.c : -1}; }
tb.addEventListener('mouseover', e=>{ const tr=e.target.closest('tr'); if(!tr) return;
  const r = e.target.closest('.ref'); const h = rowTarget(tr); if(r) h.c = +r.dataset.c;
  if(h.g!==S.hov.g || h.c!==S.hov.c){ S.hov=h; redraw(); } });
tb.addEventListener('mouseleave', ()=>{ S.hov={g:-1,c:-1}; redraw(); });
tb.addEventListener('click', e=>{
  const tr = e.target.closest('tr'); if(!tr) return;
  const tg = rowTarget(tr);
  if(e.target.matches('input[type=checkbox]')){ togglePlacedRefs(tg.c>=0 ? [tg.c] : GROUPS[tg.g].refs.filter(visibleOnSide)); return; }
  const r = e.target.closest('.ref');
  if(r){ const ci=+r.dataset.c; select(tg.g, S.sel.c===ci ? -1 : ci, false); }
  else select(tg.g, tg.c, false);
});
function select(g, c, scroll){
  S.sel = {g, c};
  rows.forEach(tr=>{ const x=rowTarget(tr); tr.classList.toggle('sel', S.mode==='group' ? x.g===g : (x.c===c && c>=0)); });
  tb.querySelectorAll('.ref').forEach(sp=>sp.classList.toggle('on', +sp.dataset.c===c));
  if(scroll){ const tr = rows.find(r=>{ const x=rowTarget(r); return S.mode==='group' ? x.g===g : x.c===c; }); if(tr) tr.scrollIntoView({block:'nearest'}); }
  redraw();
}
function updateMeta(){
  const fitted = EFF.filter(e=>!e.dnp).length, dnp = N - fitted;
  const lines = GROUPS.filter(g=>!g.dnp).length;
  document.getElementById('meta').textContent = DATA.file+' · '+fitted+' '+t('comps')+(dnp?' (+'+dnp+' '+t('dnpN')+')':'')+
    ' · '+lines+' '+t('lines')+' · '+t('generated')+' '+DATA.generated;
}

// ---------------------------------------------------------------- rysowanie
const views = ['F','B'].map(side=>{ const canvas=document.getElementById('c'+side);
  return {side, canvas, wrap:document.getElementById('w'+side), ctx:canvas.getContext('2d'), zoom:1, panx:0, pany:0, m:null}; });
let COL = {};
function readColors(){
  const cs = getComputedStyle(document.documentElement), v = n => cs.getPropertyValue(n).trim();
  COL = {bg:v('--cbg'), board:v('--cboard'), edge:v('--cedge'), silk:v('--csilk'), pad:v('--cpad'), pad1:v('--cpad1'),
    padOther:v('--cpadother'), hole:v('--chole'), ref:v('--cref'), cu:v('--ccu'),
    grp:'rgba(255,159,26,.5)', grpEdge:'#ffb547', sel:'rgba(229,55,46,.75)', selEdge:'#ff5a4f', hover:'#ffffff',
    placed:'rgba(46,158,91,.5)', dnp:'rgba(140,140,140,.9)'};
}
function baseMatrix(v){
  const r = v.canvas.getBoundingClientRect(), [x0,y0,x1,y1] = DATA.board.view || DATA.board.bbox;
  const pad = 20, s = Math.min(Math.max(r.width-2*pad,10)/(x1-x0), Math.max(r.height-2*pad,10)/(y1-y0));
  return new DOMMatrix().translate(v.panx, v.pany).scale(v.zoom)
    .translate(r.width/2, r.height/2).scale((v.side==='B'?-1:1)*s, s).translate(-(x0+x1)/2, -(y0+y1)/2);
}
function pathPad(ctx, p){
  const w=Math.max(p.w,0), h=Math.max(p.h,0); ctx.beginPath();
  if(p.s===1 && Math.abs(w-h)<1e-3){ ctx.arc(0,0,w/2,0,2*Math.PI); return; }
  if(p.s===3){ const c=Math.min(w,h)*0.25, x=w/2, y=h/2;
    ctx.moveTo(-x+c,-y); ctx.lineTo(x-c,-y); ctx.lineTo(x,-y+c); ctx.lineTo(x,y-c); ctx.lineTo(x-c,y);
    ctx.lineTo(-x+c,y); ctx.lineTo(-x,y-c); ctx.lineTo(-x,-y+c); ctx.closePath(); return; }
  const r = p.s===1 ? Math.min(w,h)/2 : p.s===9 ? Math.min(w,h)/2*p.rr/100 : 0, x=-w/2, y=-h/2;
  ctx.moveTo(x+r,y); ctx.arcTo(x+w,y,x+w,y+h,r); ctx.arcTo(x+w,y+h,x,y+h,r); ctx.arcTo(x,y+h,x,y,r); ctx.arcTo(x,y,x+w,y,r); ctx.closePath();
}
function strokeItems(ctx, items, color, minW){
  ctx.strokeStyle=color; ctx.lineCap='round';
  for(const it of items){ ctx.lineWidth=Math.max(it[it.length-1],minW); ctx.beginPath();
    if(it[0]==='l'){ ctx.moveTo(it[1],it[2]); ctx.lineTo(it[3],it[4]); } else ctx.arc(it[1],it[2],it[3],it[4],it[5],true);
    ctx.stroke(); }
}
function compPath(ctx, c, grow){
  const [a,b,cc,d]=c.bb; ctx.save(); ctx.translate(c.x,c.y); ctx.rotate(c.a*Math.PI/180);
  ctx.beginPath(); ctx.rect(a-grow,b-grow,cc-a+2*grow,d-b+2*grow); ctx.restore();
}
function compCross(ctx, c){
  const [a,b,cc,d]=c.bb; ctx.save(); ctx.translate(c.x,c.y); ctx.rotate(c.a*Math.PI/180);
  ctx.beginPath(); ctx.moveTo(a,b); ctx.lineTo(cc,d); ctx.moveTo(cc,b); ctx.lineTo(a,d); ctx.restore();
}
function draw(v){
  const dpr=window.devicePixelRatio||1, r=v.canvas.getBoundingClientRect();
  if(v.canvas.width!==Math.round(r.width*dpr) || v.canvas.height!==Math.round(r.height*dpr)){ v.canvas.width=Math.round(r.width*dpr); v.canvas.height=Math.round(r.height*dpr); }
  const ctx=v.ctx; ctx.setTransform(dpr,0,0,dpr,0,0); ctx.fillStyle=COL.bg; ctx.fillRect(0,0,r.width,r.height);
  const m=baseMatrix(v); v.m=m; ctx.setTransform(new DOMMatrix([dpr,0,0,dpr,0,0]).multiply(m));
  const px=1/Math.hypot(m.a,m.b);
  ctx.beginPath(); DATA.board.outline.forEach((p,i)=>i?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1])); ctx.closePath();
  ctx.fillStyle=COL.board; ctx.fill(); ctx.lineWidth=1.5*px; ctx.strokeStyle=COL.edge; ctx.stroke();
  if(S.cu) strokeItems(ctx, DATA.copper[v.side], COL.cu, px);
  const H = S.hov.g>=0 ? S.hov : S.sel;
  // zamontowane
  ctx.fillStyle=COL.placed;
  DATA.comps.forEach((c,ci)=>{ if(c.side===v.side && !EFF[ci].dnp && compGroup[ci]!==H.g && isPlaced(ci)){ compPath(ctx,c,0); ctx.fill(); } });
  for(const p of padsBy[v.side]){
    const own = p.c<0 || DATA.comps[p.c].side===v.side || p.l==='FB';
    ctx.save(); ctx.translate(p.x,p.y); ctx.rotate(p.r*Math.PI/180); pathPad(ctx,p);
    ctx.fillStyle = !own ? COL.padOther : p.p1 ? COL.pad1 : COL.pad; ctx.fill();
    if(p.d>0){ ctx.beginPath(); ctx.arc(0,0,p.d/2,0,2*Math.PI); ctx.fillStyle=COL.hole; ctx.fill(); }
    ctx.restore();
  }
  if(S.silk) strokeItems(ctx, DATA.silk[v.side], COL.silk, px*0.8);
  // DNP - przekreslone
  ctx.strokeStyle=COL.dnp; ctx.lineWidth=1.5*px;
  DATA.comps.forEach((c,ci)=>{ if(c.side===v.side && EFF[ci].dnp){ compCross(ctx,c); ctx.stroke(); compPath(ctx,c,0); ctx.stroke(); } });
  // podswietlenie
  if(H.g>=0){
    for(const ci of GROUPS[H.g].refs){
      const c=DATA.comps[ci]; if(c.side!==v.side) continue;
      const isSel = ci===H.c;
      compPath(ctx,c,0.1); ctx.fillStyle=isSel?COL.sel:COL.grp; ctx.fill();
      ctx.lineWidth=(isSel?2.5:1.5)*px; ctx.strokeStyle=isSel?COL.selEdge:COL.grpEdge; ctx.stroke();
      const ext=Math.max(c.bb[2]-c.bb[0], c.bb[3]-c.bb[1]);
      if(S.rings && (ext/px<26 || isSel)){ ctx.beginPath(); ctx.arc(c.x,c.y,Math.max(ext*0.8,(isSel?16:13)*px),0,2*Math.PI);
        ctx.lineWidth=(isSel?2.5:1.5)*px; ctx.strokeStyle=isSel?COL.selEdge:COL.grpEdge; ctx.stroke(); }
    }
  }
  if(S.hoverComp>=0 && DATA.comps[S.hoverComp].side===v.side){ compPath(ctx,DATA.comps[S.hoverComp],0.15); ctx.lineWidth=1.2*px; ctx.strokeStyle=COL.hover; ctx.stroke(); }
  if(S.refs){
    ctx.textAlign='center'; ctx.textBaseline='middle';
    for(const c of DATA.comps){
      if(c.side!==v.side) continue;
      const w=c.bb[2]-c.bb[0], h=c.bb[3]-c.bb[1];
      const fs=Math.min(Math.min(w,h)*0.55, Math.max(w,h)/Math.max(c.ref.length*0.65,1), 2.5);  // max 2.5 mm
      if(fs/px<7) continue;
      ctx.save(); ctx.translate(c.x,c.y); if(v.side==='B') ctx.scale(-1,1);
      ctx.font='600 '+fs+'px system-ui,sans-serif'; ctx.fillStyle=COL.ref; ctx.fillText(c.ref,0,0); ctx.restore();
    }
  }
}
let raf=0;
function redraw(){ if(!raf) raf=requestAnimationFrame(()=>{ raf=0; views.forEach(v=>{ if(v.wrap.style.display!=='none') draw(v); }); }); }

// ---------------------------------------------------------------- mysz na plytce
function hit(v, ex, ey){
  if(!v.m) return -1;
  const r=v.canvas.getBoundingClientRect(), p=v.m.inverse().transformPoint(new DOMPoint(ex-r.left, ey-r.top));
  let best=-1, bestA=Infinity;
  DATA.comps.forEach((c,ci)=>{ if(c.side!==v.side) return;
    const a=-c.a*Math.PI/180, dx=p.x-c.x, dy=p.y-c.y, lx=dx*Math.cos(a)-dy*Math.sin(a), ly=dx*Math.sin(a)+dy*Math.cos(a);
    if(lx>=c.bb[0]&&lx<=c.bb[2]&&ly>=c.bb[1]&&ly<=c.bb[3]){ const ar=(c.bb[2]-c.bb[0])*(c.bb[3]-c.bb[1]); if(ar<bestA){bestA=ar;best=ci;} } });
  return best;
}
const tip=document.getElementById('tip');
views.forEach(v=>{
  let drag=null;
  v.canvas.addEventListener('wheel', e=>{ e.preventDefault();
    const r=v.canvas.getBoundingClientRect(), mx=e.clientX-r.left, my=e.clientY-r.top;
    const z=Math.min(Math.max(v.zoom*Math.pow(1.0015,-e.deltaY),0.5),60);
    v.panx=mx-(mx-v.panx)*z/v.zoom; v.pany=my-(my-v.pany)*z/v.zoom; v.zoom=z; redraw(); }, {passive:false});
  v.canvas.addEventListener('mousedown', e=>{ drag={x:e.clientX,y:e.clientY,px:v.panx,py:v.pany,moved:false}; });
  window.addEventListener('mousemove', e=>{ if(!drag) return; const dx=e.clientX-drag.x, dy=e.clientY-drag.y;
    if(Math.abs(dx)+Math.abs(dy)>3){ drag.moved=true; v.canvas.classList.add('drag'); }
    if(drag.moved){ v.panx=drag.px+dx; v.pany=drag.py+dy; redraw(); } });
  window.addEventListener('mouseup', e=>{ if(!drag) return; const d=drag; drag=null; v.canvas.classList.remove('drag');
    if(d.moved || e.target!==v.canvas) return;
    const ci=hit(v,e.clientX,e.clientY);
    if(ci<0){ select(-1,-1,false); return; }
    let rebuild=false;
    if(S.query){ S.query=''; document.getElementById('q').value=''; rebuild=true; }
    if(isPlaced(ci) && !S.showPlaced){ S.showPlaced=true; document.getElementById('optPlaced').checked=true; rebuild=true; }
    if(EFF[ci].dnp && !S.showDnp){ S.showDnp=true; document.getElementById('optDnp').checked=true; rebuild=true; }
    if(rebuild) buildTable();
    select(compGroup[ci], ci, true); });
  v.canvas.addEventListener('mousemove', e=>{
    if(drag && drag.moved){ tip.style.display='none'; return; }
    const ci=hit(v,e.clientX,e.clientY);
    if(ci!==S.hoverComp){ S.hoverComp=ci; redraw(); }
    if(ci>=0){ const c=DATA.comps[ci], ef=EFF[ci], g=GROUPS[compGroup[ci]];
      tip.innerHTML='<b>'+esc(c.ref)+'</b> &nbsp;'+esc(ef.val)+(ef.dnp?' &nbsp;[DNP]':'')+'<br>'+esc(ef.fp)+(ef.desc?'<br>'+esc(ef.desc):'')+'<br>'+t('qtyInGroup')+': '+g.refs.length;
      tip.style.display='block'; tip.style.left=(e.clientX+14)+'px'; tip.style.top=(e.clientY+14)+'px';
    } else tip.style.display='none'; });
  v.canvas.addEventListener('mouseenter', ()=>{ if(S.hov.g>=0){ S.hov={g:-1,c:-1}; redraw(); } });
  v.canvas.addEventListener('mouseleave', ()=>{ tip.style.display='none'; if(S.hoverComp>=0){ S.hoverComp=-1; redraw(); } });
});

// ---------------------------------------------------------------- kontrolki
function setOn(id, attr, val){ document.querySelectorAll('#'+id+' button').forEach(b=>b.classList.toggle('on', b.dataset[attr]===val)); }
function applyLang(){
  document.documentElement.lang=S.lang; setOn('langbtns','l',S.lang);
  document.querySelectorAll('[data-t]').forEach(el=>el.textContent=t(el.dataset.t));
  document.getElementById('q').placeholder=t('search');
  document.getElementById('reset').title=t('fitTitle');
  document.getElementById('ringsLbl').title=t('ringsTitle');
  document.getElementById('expHtml').title=t('expTitle');
  document.getElementById('expCsv').title=t('expTitle');
  document.getElementById('theme').textContent = S.theme==='dark' ? t('themeLight') : t('themeDark');
  const sel=document.getElementById('variant');
  sel.innerHTML='<option value="0">'+esc(t('noVariant'))+'</option>'+DATA.variants.map((v,i)=>'<option value="'+(i+1)+'">'+esc(v.name)+'</option>').join('');
  sel.value=String(S.variant);
  buildTable();
}
function applyTheme(){ document.documentElement.dataset.theme=S.theme; readColors();
  document.getElementById('theme').textContent = S.theme==='dark' ? t('themeLight') : t('themeDark'); redraw(); }
function setSide(s){ S.side=s; setOn('sidebtns','s',s); views.forEach(v=>v.wrap.style.display=s.includes(v.side)?'':'none'); buildTable(); redraw(); }
function setMode(m){ S.mode=m; lsSet('mode',m); setOn('modebtns','m',m); buildTable(); select(S.sel.g, S.sel.c, true); }
document.getElementById('langbtns').addEventListener('click', e=>{ if(e.target.dataset.l){ S.lang=e.target.dataset.l; lsSet('lang',S.lang); applyLang(); } });
document.getElementById('theme').addEventListener('click', ()=>{ S.theme = S.theme==='dark'?'light':'dark'; lsSet('theme',S.theme); applyTheme(); });
document.getElementById('modebtns').addEventListener('click', e=>{ if(e.target.dataset.m) setMode(e.target.dataset.m); });
document.getElementById('sidebtns').addEventListener('click', e=>{ if(e.target.dataset.s) setSide(e.target.dataset.s); });
document.getElementById('variant').addEventListener('change', e=>{ S.variant=+e.target.value; lsSet('variant',S.variant); applyVariant(); buildTable(); redraw(); });
document.getElementById('q').addEventListener('input', e=>{ S.query=e.target.value; buildTable(); });
document.getElementById('optSilk').addEventListener('change', e=>{ S.silk=e.target.checked; redraw(); });
document.getElementById('optCu').addEventListener('change', e=>{ S.cu=e.target.checked; redraw(); });
document.getElementById('optRef').addEventListener('change', e=>{ S.refs=e.target.checked; redraw(); });
document.getElementById('optRings').checked = S.rings;
document.getElementById('optRings').addEventListener('change', e=>{ S.rings=e.target.checked; lsSet('rings',S.rings); redraw(); });
document.getElementById('optPlaced').addEventListener('change', e=>{ S.showPlaced=e.target.checked; buildTable(); redraw(); });
document.getElementById('optDnp').addEventListener('change', e=>{ S.showDnp=e.target.checked; buildTable(); redraw(); });
function resetView(){ views.forEach(v=>{ v.zoom=1; v.panx=0; v.pany=0; }); redraw(); }

// ---------------------------------------------------------------- eksport raportu (zawsze po angielsku)
const STATUS = {placed:'Placed', todo:'Not placed', dnp:'DNP (do not populate)'};
function compStatus(ci){ return EFF[ci].dnp ? 'dnp' : isPlaced(ci) ? 'placed' : 'todo'; }
function variantName(){ return S.variant>0 ? DATA.variants[S.variant-1].name : 'No variations'; }
function stamp(){ const d=new Date(), p=n=>String(n).padStart(2,'0');
  return {text: d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes()),
          file: d.getFullYear()+p(d.getMonth()+1)+p(d.getDate())+'-'+p(d.getHours())+p(d.getMinutes())}; }
function download(name, mime, text){
  const a=document.createElement('a'); a.href=URL.createObjectURL(new Blob([text],{type:mime})); a.download=name;
  document.body.appendChild(a); a.click(); setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}
function fileBase(){ return (DATA.title||'board').replace(/[^\w.-]+/g,'_')+'_assembly_report_'+stamp().file; }
function exportCsv(){
  const q = s => '"'+String(s).replace(/"/g,'""')+'"';
  const lines = [['Designator','Status','Value','Footprint','Description','Library Ref','Side'].map(q).join(',')];
  const order = {todo:0, placed:1, dnp:2};
  DATA.comps.map((c,ci)=>ci)
    .sort((a,b)=> (order[compStatus(a)]-order[compStatus(b)]) || natCmp(DATA.comps[a].ref, DATA.comps[b].ref))
    .forEach(ci=>{ const c=DATA.comps[ci], e=EFF[ci];
      lines.push([c.ref, STATUS[compStatus(ci)], e.val, e.fp, e.desc, e.lib, c.side==='B'?'Bottom':'Top'].map(q).join(',')); });
  download(fileBase()+'.csv', 'text/csv;charset=utf-8', '\ufeff'+lines.join('\r\n')+'\r\n');
}
function exportHtml(){
  const st = stamp();
  const cnt = {placed:0, todo:0, dnp:0};
  DATA.comps.forEach((c,ci)=>cnt[compStatus(ci)]++);
  const fitted = cnt.placed + cnt.todo, pct = fitted ? Math.round(100*cnt.placed/fitted) : 0;
  // grupy wg wartosci, rozbite na status
  const section = (key) => {
    const rowsH = [];
    GROUPS.forEach(g=>{
      const refs = g.refs.filter(ci=>compStatus(ci)===key);
      if(!refs.length) return;
      rowsH.push('<tr><td class="n">'+(rowsH.length+1)+'</td><td class="n">'+refs.length+'</td><td><b>'+esc(g.val)+'</b></td><td>'+esc(g.fp)+'</td><td>'+esc(g.desc)+
        '</td><td class="refs">'+refs.map(ci=>esc(DATA.comps[ci].ref)+(DATA.comps[ci].side==='B'?' (B)':'')).join(', ')+'</td></tr>');
    });
    const total = GROUPS.reduce((s,g)=>s+g.refs.filter(ci=>compStatus(ci)===key).length, 0);
    return '<h2 class="'+key+'">'+STATUS[key]+' <span>'+total+' components, '+rowsH.length+' lines</span></h2>'+
      (rowsH.length ? '<table><thead><tr><th>#</th><th>Qty</th><th>Value</th><th>Footprint</th><th>Description</th><th>Designators</th></tr></thead><tbody>'+rowsH.join('')+'</tbody></table>'
                    : '<p class="none">None.</p>');
  };
  const html = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Assembly report – '+esc(DATA.title)+'</title><style>'+
    'body{font:13px/1.45 system-ui,"Segoe UI",Roboto,sans-serif;color:#1d2329;margin:28px;max-width:1100px}'+
    'h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:26px 0 8px;padding:6px 10px;border-radius:5px}h2 span{font-weight:400;color:#555;font-size:12px;margin-left:8px}'+
    'h2.todo{background:#fdecea;border-left:4px solid #e5372e}h2.placed{background:#e8f5ee;border-left:4px solid #2e9e5b}h2.dnp{background:#eef0f2;border-left:4px solid #7a7f87}'+
    '.meta{color:#555;margin-bottom:14px;width:auto}.meta td{padding:1px 14px 1px 0;border:0}'+
    '.sum{display:flex;gap:12px;margin:10px 0}.sum div{border:1px solid #dfe2e6;border-radius:6px;padding:8px 14px;min-width:120px}.sum b{display:block;font-size:20px}'+
    '.bar{height:8px;background:#eef0f2;border-radius:4px;overflow:hidden;max-width:520px}.bar i{display:block;height:100%;background:#2e9e5b}'+
    'table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid #e3e6ea;padding:4px 8px;text-align:left;vertical-align:top}'+
    'th{background:#fafbfc;font-size:12px;color:#555}td.n{text-align:right;width:1%;white-space:nowrap}td.refs{font-family:Consolas,monospace;font-size:12px}'+
    '.none{color:#777;font-style:italic}.foot{margin-top:24px;color:#888;font-size:11px}'+
    '@media print{body{margin:10mm}h2{break-after:avoid}tr{break-inside:avoid}}</style></head><body>'+
    '<h1>Assembly report – '+esc(DATA.title)+'</h1>'+
    '<table class="meta"><tr><td>PCB file</td><td><b>'+esc(DATA.file)+'</b></td></tr><tr><td>Variant</td><td><b>'+esc(variantName())+'</b></td></tr>'+
    '<tr><td>BOM generated</td><td>'+esc(DATA.generated)+'</td></tr><tr><td>Report created</td><td>'+st.text+'</td></tr></table>'+
    '<div class="sum"><div>Placed<b>'+cnt.placed+'</b></div><div>Not placed<b>'+cnt.todo+'</b></div><div>DNP<b>'+cnt.dnp+'</b></div><div>Progress<b>'+pct+' %</b></div></div>'+
    '<div class="bar"><i style="width:'+pct+'%"></i></div>'+
    section('todo') + section('placed') + (cnt.dnp ? section('dnp') : '') +
    '<p class="foot">(B) = bottom side. Placed status is taken from the interactive BOM in the browser where this report was created.</p></body></html>';
  download(fileBase()+'.html', 'text/html;charset=utf-8', html);
}
document.getElementById('expHtml').addEventListener('click', exportHtml);
document.getElementById('expCsv').addEventListener('click', exportCsv);
document.getElementById('reset').addEventListener('click', resetView);
document.addEventListener('keydown', e=>{
  if(e.target.tagName==='INPUT' && e.target.type==='search' || e.target.tagName==='SELECT') return;
  if(e.key==='ArrowDown' || e.key==='ArrowUp'){ e.preventDefault(); if(!rows.length) return;
    let i=rows.findIndex(tr=>{ const x=rowTarget(tr); return S.mode==='group' ? x.g===S.sel.g : x.c===S.sel.c; });
    i = i<0 ? 0 : Math.min(Math.max(i+(e.key==='ArrowDown'?1:-1),0),rows.length-1);
    const x=rowTarget(rows[i]); select(x.g, x.c, true);
  } else if(e.key===' ' && S.sel.g>=0){ e.preventDefault();
    const cis = S.mode==='single' && S.sel.c>=0 ? [S.sel.c] : GROUPS[S.sel.g].refs.filter(visibleOnSide);
    if(!GROUPS[S.sel.g].dnp){ togglePlacedRefs(cis); select(S.sel.g, S.sel.c, true); }
  } else if(e.key==='0') resetView();
  else if(e.key==='Escape') select(-1,-1,false);
});
(()=>{ const sp=document.getElementById('split'), pane=document.getElementById('bompane'); let on=false;
  sp.addEventListener('mousedown',e=>{on=true;e.preventDefault();});
  window.addEventListener('mousemove',e=>{ if(on){ pane.style.width=Math.max(280,Math.min(e.clientX,window.innerWidth-200))+'px'; redraw(); }});
  window.addEventListener('mouseup',()=>on=false); })();
window.addEventListener('resize', redraw);
if(!DATA.variants.length) document.getElementById('varwrap').title='Brak wariantów w projekcie / no variants in project';
applyVariant(); applyTheme(); setOn('modebtns','m',S.mode); applyLang(); setSide('FB');
</script>
</body>
</html>
"""


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description='Interaktywny BOM (HTML) z pliku Altium .PcbDoc')
    ap.add_argument('pcbdoc', nargs='?', help='plik .PcbDoc (domyslnie pierwszy w folderze skryptu)')
    ap.add_argument('-o', '--output', help='plik wyjsciowy HTML (domyslnie BOM/<projekt>_ibom.html)')
    ap.add_argument('-t', '--title', help='tytul strony (domyslnie nazwa projektu .PrjPcb)')
    ap.add_argument('-p', '--prj', help='plik .PrjPcb z wariantami (domyslnie pierwszy obok .PcbDoc)')
    args = ap.parse_args()

    pcb = args.pcbdoc
    if not pcb:
        found = sorted(glob.glob(os.path.join(here, '*.PcbDoc')))
        if not found:
            sys.exit('Nie znaleziono pliku *.PcbDoc - podaj sciezke jako argument.')
        pcb = found[0]
    pcb = os.path.abspath(pcb)
    folder = os.path.dirname(pcb)

    prj = args.prj or find_project(pcb)

    title = args.title or os.path.splitext(os.path.basename(prj or pcb))[0]
    out = os.path.abspath(args.output or os.path.join(folder, 'BOM', title + '_ibom.html'))
    os.makedirs(os.path.dirname(out), exist_ok=True)

    data, meta = parse_pcbdoc(pcb)
    data['variants'] = parse_variants(prj, data['comps'], meta)
    data['file'] = os.path.basename(pcb)
    data['title'] = title
    data['generated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')

    js = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    safe_title = title.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    page = HTML_TEMPLATE.replace('__TITLE__', safe_title).replace('__DATA__', js)
    with open(out, 'w', encoding='utf-8') as f:
        f.write(page)

    nb = sum(1 for c in data['comps'] if c['side'] == 'B')
    print('Komponenty: %d (gora %d, dol %d), pady: %d, warianty: %d'
          % (len(data['comps']), len(data['comps']) - nb, nb, len(data['pads']), len(data['variants'])))
    print('Zapisano: %s' % out)


if __name__ == '__main__':
    main()
