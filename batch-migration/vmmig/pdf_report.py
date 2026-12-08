"""PDF assessment report (reportlab).

Fills a styled PDF from the assessment results produced by `rules.decide` / `Context.assess`
(the same dicts written to <workdir>/.../assessment.json and assessment_report.json).

Standalone usage:
    python -m vmmig.pdf_report --out report.pdf assessment_report.json
    python -m vmmig.pdf_report --out report.pdf vmmig-runs/            # every */assessment.json below
    python -m vmmig.pdf_report --out report.pdf --discovery discovery.json assessment_report.json
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from reportlab.graphics.charts.barcharts import HorizontalBarChart, VerticalBarChart
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (CondPageBreak, KeepTogether, NextPageTemplate, PageBreak, PageTemplate, Frame,
                                Paragraph, Spacer, Table, TableStyle, BaseDocTemplate)
from xml.sax.saxutils import escape

from . import sizes

EOL_URL = "https://learn.microsoft.com/azure/virtual-machines/sizes/lifecycle/retirements-and-capacity-restrictions"
from .warning import WARNING_TEXT, WARNING_TITLE

NOT_ASSESSED = "NOT_ASSESSED"
STATUS_ORDER = ["GO", "ACTION_REQUIRED", "NOT_FEASIBLE", "INCOMPLETE", "OUT_OF_SCOPE", NOT_ASSESSED]
STATUS_LABEL = {"GO": "Go", "ACTION_REQUIRED": "Action required", "NOT_FEASIBLE": "Not feasible",
                "INCOMPLETE": "Incomplete", "OUT_OF_SCOPE": "Out of scope", NOT_ASSESSED: "Not assessed"}
STATUS_COLOR = {"GO": colors.HexColor("#1e7e34"), "ACTION_REQUIRED": colors.HexColor("#d98200"),
                "NOT_FEASIBLE": colors.HexColor("#c00000"), "INCOMPLETE": colors.HexColor("#7a3db8"),
                "OUT_OF_SCOPE": colors.HexColor("#888888"), NOT_ASSESSED: colors.HexColor("#bbbbbb")}
PATH_LABEL = {"resize": "In-place resize", "rebuild": "Rebuild (same gen.)",
              "modernize-inplace": "Modernize in place", "modernize-rebuild": "Modernize + rebuild",
              None: "n/a"}
EFFORT_COLOR = {"None": colors.HexColor("#1e7e34"), "Low": colors.HexColor("#5cb85c"),
                "Medium": colors.HexColor("#d98200"), "High": colors.HexColor("#e05a00"),
                "Blocker": colors.HexColor("#c00000")}
AZURE = colors.HexColor("#0078d4")
DARK = colors.HexColor("#1b1f24")
LIGHT = colors.HexColor("#f3f6f9")
GRID = colors.HexColor("#d0d7de")

_ss = getSampleStyleSheet()
H1 = ParagraphStyle("h1", parent=_ss["Heading1"], textColor=AZURE, fontSize=18, spaceAfter=6)
H2 = ParagraphStyle("h2", parent=_ss["Heading2"], textColor=DARK, fontSize=13, spaceBefore=8, spaceAfter=4)
BODY = ParagraphStyle("body", parent=_ss["BodyText"], fontSize=9, leading=12)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=7.5, leading=9.5)
CELL = ParagraphStyle("cell", parent=BODY, fontSize=7.5, leading=9)
CELL_W = ParagraphStyle("cellw", parent=CELL, textColor=colors.white, fontName="Helvetica-Bold")


def _p(text, style=CELL):
    return Paragraph(escape(str(text)) if text not in (None, "") else "-", style)


def _short(s):
    return sizes.short(s) if s else "-"


def _os(a):
    o = a.get("os") or {}
    if not o.get("family"):
        return "?"
    v = o.get("version")
    if isinstance(v, (list, tuple)):
        v = ".".join(str(x) for x in v)
    return f"{o['family']} {v}" if v else o["family"]


def _series(size):
    p = sizes.parse(sizes.norm(size) or "")
    if not p:
        return "?"
    return f"{p['family']}{p['feat']} v{p['ver']}"


def _counter_sorted(c: Counter, order=None, limit=None):
    items = [(k, c[k]) for k in order if c.get(k)] if order else c.most_common()
    return items[:limit] if limit else items


# --------------------------------------------------------------------------- charts
def _no_data(w, h, msg="No data"):
    d = Drawing(w, h)
    d.add(String(w / 2, h / 2, msg, textAnchor="middle", fontSize=9, fillColor=colors.grey))
    return d


def pie_chart(items, colormap=None, w=240, h=150, title=None):
    items = [(k, v) for k, v in items if v]
    if not items:
        return _no_data(w, h)
    d = Drawing(w, h)
    pie = Pie()
    pie.x, pie.y, pie.width, pie.height = 10, 10, h - 30, h - 30
    pie.data = [v for _, v in items]
    pie.labels = [str(v) for _, v in items]
    pie.simpleLabels = 1
    pie.sideLabels = 0
    pie.slices.strokeColor = colors.white
    pie.slices.strokeWidth = 1.2
    pie.slices.fontColor = colors.white
    pie.slices.fontName = "Helvetica-Bold"
    pie.slices.labelRadius = 0.65
    palette = [AZURE, colors.HexColor("#50e6ff"), colors.HexColor("#8661c5"), colors.HexColor("#ffb900"),
               colors.HexColor("#e74856"), colors.HexColor("#00b294"), colors.grey]
    for i, (k, _) in enumerate(items):
        pie.slices[i].fillColor = (colormap or {}).get(k, palette[i % len(palette)])
    d.add(pie)
    lg = Legend()
    lg.x, lg.y = h - 5, h - 30
    lg.fontSize = 8
    lg.boxAnchor = "nw"
    lg.alignment = "right"
    lg.columnMaximum = 8
    lg.dx = lg.dy = 8
    lg.deltay = 11
    lg.colorNamePairs = [(pie.slices[i].fillColor, f"{lbl} ({v})") for i, (lbl, v) in
                         enumerate((STATUS_LABEL.get(k, k), v) for k, v in items)]
    d.add(lg)
    if title:
        d.add(String(0, h - 8, title, fontSize=9, fontName="Helvetica-Bold", fillColor=DARK))
    return d


def hbar_chart(items, w=250, h=None, color=AZURE, title=None, label_w=110):
    items = [(k, v) for k, v in items if v]
    if not items:
        return _no_data(w, h or 80)
    h = h or max(70, 18 * len(items) + 30)
    d = Drawing(w, h)
    bc = HorizontalBarChart()
    bc.x, bc.y = label_w, 10
    bc.width, bc.height = w - label_w - 25, h - 30
    rev = list(reversed(items))
    bc.data = [[v for _, v in rev]]
    bc.categoryAxis.categoryNames = [str(k)[:28] for k, _ in rev]
    bc.categoryAxis.labels.fontSize = 7.5
    bc.categoryAxis.labels.dx = -3
    bc.categoryAxis.labels.boxAnchor = "e"
    bc.valueAxis.valueMin = 0
    mx = max(v for _, v in items)
    bc.valueAxis.valueMax = mx + max(1, round(mx * 0.15))
    bc.valueAxis.valueStep = max(1, round(mx / 5)) if mx > 5 else 1
    bc.valueAxis.labels.fontSize = 7
    bc.bars[0].fillColor = color
    bc.bars[0].strokeColor = None
    bc.barLabelFormat = "%d"
    bc.barLabels.fontSize = 7
    bc.barLabels.boxAnchor = "w"
    bc.barLabels.dx = 3
    bc.valueAxis.visibleGrid = 1
    bc.valueAxis.gridStrokeColor = GRID
    d.add(bc)
    if title:
        d.add(String(0, h - 8, title, fontSize=9, fontName="Helvetica-Bold", fillColor=DARK))
    return d


def capacity_chart(cur_vcpu, tgt_vcpu, cur_mem, tgt_mem, w=250, h=150, title=None):
    if not (cur_vcpu or tgt_vcpu or cur_mem or tgt_mem):
        return _no_data(w, h)
    d = Drawing(w, h)
    bc = VerticalBarChart()
    bc.x, bc.y, bc.width, bc.height = 35, 20, w - 50, h - 60
    bc.data = [[cur_vcpu, cur_mem], [tgt_vcpu, tgt_mem]]
    bc.categoryAxis.categoryNames = ["vCPU", "Memory (GiB)"]
    bc.categoryAxis.labels.fontSize = 8
    bc.valueAxis.valueMin = 0
    bc.valueAxis.valueMax = max(cur_vcpu, tgt_vcpu, cur_mem, tgt_mem) * 1.15
    bc.valueAxis.labels.fontSize = 7
    bc.valueAxis.visibleGrid = 1
    bc.valueAxis.gridStrokeColor = GRID
    bc.bars[0].fillColor = colors.HexColor("#a0a7b0")
    bc.bars[1].fillColor = AZURE
    bc.bars.strokeColor = None
    bc.barLabelFormat = "%d"
    bc.barLabels.fontSize = 7
    bc.barLabels.nudge = 6
    bc.groupSpacing = 12
    d.add(bc)
    lg = Legend()
    lg.x, lg.y = 40, h - 20
    lg.fontSize = 7.5
    lg.alignment = "right"
    lg.columnMaximum = 1
    lg.deltax = 60
    lg.dx = lg.dy = 7
    lg.colorNamePairs = [(bc.bars[0].fillColor, "Current"), (bc.bars[1].fillColor, "Target")]
    d.add(lg)
    if title:
        d.add(String(0, h - 8, title, fontSize=9, fontName="Helvetica-Bold", fillColor=DARK))
    return d


# --------------------------------------------------------------------------- data
def normalize(assessments, rows=None, runs=None):
    """Return a list of report entries.  `assessments` is a list of assessment dicts (or a
    {key: assessment} mapping, combined with rows={key: VmRow dict} and runs={key: run})."""
    out = []
    if isinstance(assessments, dict):
        keys = list(rows.keys()) if rows else list(assessments.keys())
        for k in keys:
            a = dict(assessments.get(k) or {})
            r = (rows or {}).get(k) or {}
            a.setdefault("vm", r.get("name"))
            a.setdefault("current_size", r.get("size"))
            a.setdefault("resource_group", r.get("resource_group"))
            a.setdefault("subscription_id", r.get("subscription"))
            if r.get("resource_id"):
                a.setdefault("resource_id", r["resource_id"])
            if not a.get("power_state") and r.get("power"):
                a["power_state"] = r["power"]
            if not a.get("status"):
                a["status"] = NOT_ASSESSED
                a.setdefault("target", r.get("target"))
            run = (runs or {}).get(k)
            if run:
                a["migration"] = run.get("status")
            out.append(a)
    else:
        for a in assessments or []:
            a = dict(a)
            a["status"] = a.get("status") or NOT_ASSESSED
            out.append(a)
    return out


def stats(entries):
    st = Counter(e["status"] for e in entries)
    paths = Counter(PATH_LABEL.get(e.get("path"), e.get("path")) for e in entries
                    if e["status"] in ("GO", "ACTION_REQUIRED", "INCOMPLETE") and e.get("path"))
    moves = Counter(f"{_series(e.get('current_size'))} > {_series(e.get('target'))}" for e in entries
                    if e.get("target") and e["status"] != NOT_ASSESSED)
    codes = Counter()
    for e in entries:
        for k in ("blockers", "actions", "incomplete"):
            for i in e.get(k) or []:
                codes[i.get("code") or "?"] += 1
    oses = Counter(("Windows" if (e.get("os") or {}).get("windows") else "Linux") if (e.get("os") or {}).get("family")
                   else "Unknown" for e in entries if e["status"] != NOT_ASSESSED)
    cap = {"cur_vcpu": 0, "tgt_vcpu": 0, "cur_mem": 0, "tgt_mem": 0}
    for e in entries:
        c, t = e.get("current_spec") or {}, e.get("target_spec") or {}
        if c and t:
            cap["cur_vcpu"] += c.get("vcpu") or 0
            cap["tgt_vcpu"] += t.get("vcpu") or 0
            cap["cur_mem"] += c.get("mem_gb") or 0
            cap["tgt_mem"] += t.get("mem_gb") or 0
    gen = Counter((e.get("generation") or "?") for e in entries if e["status"] != NOT_ASSESSED)
    price = Counter(_price_label(e) for e in entries if e["status"] != NOT_ASSESSED)
    tgt_reg = sum(1 for e in entries if "REGIONAL_2027" in ((e.get("price_impact") or {}).get("target_codes") or []))
    needs_gen2 = sum(1 for e in entries if (e.get("flags") or {}).get("needs_gen2"))
    needs_nvme = sum(1 for e in entries if (e.get("flags") or {}).get("needs_nvme"))
    return {"total": len(entries), "status": st, "paths": paths, "moves": moves, "codes": codes, "os": oses,
            "cap": cap, "gen": gen, "price": price, "target_regional": tgt_reg, "needs_gen2": needs_gen2, "needs_nvme": needs_nvme,
            "ready": st.get("GO", 0), "assessed": len(entries) - st.get(NOT_ASSESSED, 0)}


# --------------------------------------------------------------------------- page decoration
def _decorate(title, generated):
    def draw(canv, doc):
        w, h = doc.pagesize
        canv.saveState()
        canv.setFillColor(AZURE)
        canv.rect(0, h - 9 * mm, w, 9 * mm, stroke=0, fill=1)
        canv.setFillColor(colors.white)
        canv.setFont("Helvetica-Bold", 9)
        canv.drawString(12 * mm, h - 6 * mm, title)
        canv.setFont("Helvetica", 8)
        canv.drawRightString(w - 12 * mm, h - 6 * mm, generated)
        canv.setFillColor(colors.HexColor("#c00000"))
        canv.setFont("Helvetica-Bold", 6.5)
        canv.drawString(12 * mm, 6 * mm, WARNING_TITLE)
        canv.setFillColor(colors.grey)
        canv.setFont("Helvetica", 7.5)
        canv.drawRightString(w - 12 * mm, 6 * mm, f"Page {doc.page}")
        canv.restoreState()
    return draw


def _cover(canv, doc):
    w, h = doc.pagesize
    canv.saveState()
    canv.setFillColor(AZURE)
    canv.rect(0, h - 70 * mm, w, 70 * mm, stroke=0, fill=1)
    canv.setFillColor(colors.HexColor("#005a9e"))
    canv.rect(0, h - 74 * mm, w, 4 * mm, stroke=0, fill=1)
    canv.setFillColor(colors.white)
    canv.setFont("Helvetica-Bold", 26)
    canv.drawString(18 * mm, h - 32 * mm, "Azure VM migration")
    canv.setFont("Helvetica", 17)
    canv.drawString(18 * mm, h - 44 * mm, "Assessment report  -  v1/v2 to v6/v7 (v5 fallback)")
    canv.setFont("Helvetica", 10)
    canv.drawString(18 * mm, h - 58 * mm, doc._vmmig_meta)
    canv.setFillColor(colors.grey)
    canv.setFont("Helvetica", 7.5)
    canv.drawRightString(w - 12 * mm, 6 * mm, "Page 1")
    canv.restoreState()


def _kpi_table(s, width):
    cards = [("VMs", s["total"], AZURE)] + [(STATUS_LABEL[k], s["status"].get(k, 0), STATUS_COLOR[k])
                                              for k in STATUS_ORDER if k != "OUT_OF_SCOPE" or s["status"].get(k)]
    cards = [c for c in cards if c[0] != STATUS_LABEL[NOT_ASSESSED] or c[1]]
    big = ParagraphStyle("kpi", parent=BODY, fontSize=22, leading=26, alignment=TA_CENTER, textColor=colors.white,
                         fontName="Helvetica-Bold")
    lab = ParagraphStyle("kpil", parent=BODY, fontSize=8, alignment=TA_CENTER, textColor=colors.white)
    row = [[Paragraph(str(v), big), Paragraph(escape(n), lab)] for n, v, _ in cards]
    t = Table([row], colWidths=[width / len(cards)] * len(cards))
    style = [("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 8),
             ("BOTTOMPADDING", (0, 0), (-1, -1), 8), ("LINEAFTER", (0, 0), (-2, -1), 3, colors.white)]
    for i, (_, _, c) in enumerate(cards):
        style.append(("BACKGROUND", (i, 0), (i, 0), c))
    t.setStyle(TableStyle(style))
    return t


def _grid(cells, width, cols=2):
    rows = [cells[i:i + cols] + [""] * (cols - len(cells[i:i + cols])) for i in range(0, len(cells), cols)]
    t = Table(rows, colWidths=[width / cols] * cols)
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (0, 0), (-1, -1), "LEFT"),
                           ("BOX", (0, 0), (-1, -1), 0.5, GRID), ("INNERGRID", (0, 0), (-1, -1), 0.5, GRID),
                           ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    return t


def _status_cell(st):
    return Table([[Paragraph(escape(STATUS_LABEL.get(st, st)), CELL_W)]],
                 style=[("BACKGROUND", (0, 0), (-1, -1), STATUS_COLOR.get(st, colors.grey)),
                        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                        ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)])


def _table_style(header_bg=DARK):
    return [("BACKGROUND", (0, 0), (-1, 0), header_bg), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7.5),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, LIGHT]),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, GRID), ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]


# --------------------------------------------------------------------------- sections
def _summary_section(entries, s, width):
    story = [Paragraph("Executive summary", H1), _kpi_table(s, width), Spacer(1, 8)]
    pct = (100 * s["ready"] / s["assessed"]) if s["assessed"] else 0
    cap = s["cap"]
    bullets = [
        f"<b>{s['assessed']}</b> of {s['total']} VM(s) assessed; <b>{s['ready']}</b> ({pct:.0f}%) can be migrated "
        f"as-is (GO), <b>{s['status'].get('ACTION_REQUIRED', 0)}</b> need preparation and "
        f"<b>{s['status'].get('NOT_FEASIBLE', 0)}</b> cannot move to the requested target.",
        f"<b>{s['needs_gen2']}</b> VM(s) need a Gen1 to Gen2 conversion and <b>{s['needs_nvme']}</b> a SCSI to NVMe "
        f"controller change (v6/v7 sizes are Gen2 / NVMe only).",
    ]
    if cap["cur_vcpu"]:
        bullets.append(f"Capacity change for assessed VMs: vCPU {cap['cur_vcpu']} &#8594; <b>{cap['tgt_vcpu']}</b>, "
                       f"memory {cap['cur_mem']:.0f} &#8594; <b>{cap['tgt_mem']:.0f}</b> GiB.")
    pr = s["price"]
    imp_n = sum(v for k, v in pr.items() if k not in ("Not impacted", "Unknown"))
    bullets.insert(0, f"Feb-2027 price changes: <b>{imp_n}</b> assessed VM(s) impacted - "
                      f"{pr.get('Regional increase', 0)} by the regional increase only, "
                      f"{pr.get('v1/v2 legacy', 0)} by the v1/v2 legacy update only, "
                      f"{pr.get('Regional + legacy', 0)} by both; {pr.get('Not impacted', 0)} not impacted"
                      + (f", {pr['Unknown']} unknown" if pr.get("Unknown") else "") + "."
                      + (f" {s['target_regional']} chosen target(s) are themselves subject to the regional increase."
                         if s["target_regional"] else ""))
    eol_n = [e for e in entries if _eol(e, "current")]
    if eol_n:
        dates = Counter(_eol(e, "current")["date"] for e in eol_n)
        bullets.insert(1, f"End of life announced for <b>{len(eol_n)}</b> current size(s): "
                          + ", ".join(f"{n} on {d}" for d, n in sorted(dates.items())) + ".")
    tgt_eol = sum(1 for e in entries if _eol(e, "target"))
    if tgt_eol:
        bullets.append(f"<b>{tgt_eol}</b> chosen target size(s) are themselves announced for retirement.")
    bullets.append(f'Retirement dates: <link href="{EOL_URL}" color="blue">Microsoft Learn - VM size retirements '
                   f'and capacity restrictions</link> (a date is shown only when one is announced there).')
    osn = s["os"]
    bullets.append("OS split: " + ", ".join(f"{k} {v}" for k, v in osn.most_common()) + ".")
    alts = sum(1 for e in entries if e.get("alternative"))
    if alts:
        bullets.append(f"<b>{alts}</b> VM(s) have a suggested alternative target size (see VM details).")
    for b in bullets:
        story.append(Paragraph("&#8226; " + b, BODY))
    story.append(Spacer(1, 8))
    cw = width / 3 - 10
    story.append(_grid([
        pie_chart(_counter_sorted(s["status"], STATUS_ORDER), STATUS_COLOR, w=cw, h=160, title="Assessment verdict"),
        hbar_chart(_counter_sorted(s["paths"]), w=cw, h=160, title="Migration path", label_w=100),
        capacity_chart(cap["cur_vcpu"], cap["tgt_vcpu"], cap["cur_mem"], cap["tgt_mem"], w=cw, h=160,
                       title="Capacity: current vs target"),
        hbar_chart(_counter_sorted(s["moves"], limit=8), w=cw, h=160, color=colors.HexColor("#8661c5"),
                   title="Series move (top 8)", label_w=90),
        pie_chart(_counter_sorted(s["price"], list(PRICE_COLOR)), PRICE_COLOR, w=cw, h=160,
                  title="Feb-2027 price impact (current size)"),
        hbar_chart(_counter_sorted(s["codes"], limit=8), w=cw, h=160, color=colors.HexColor("#d98200"),
                   title="Top findings", label_w=110),
    ], width, cols=3))
    return story


def _vm_table(entries, width):
    hdr = ["VM", "Resource group", "Current", "Target", "Status", "Price impact / EOL", "Path", "Key findings", "Alternative"]
    data = [[_p(h, CELL_W) for h in hdr]]
    for e in entries:
        reasons = [i["message"] for k in ("blockers", "actions", "incomplete") for i in e.get(k) or []]
        txt = "; ".join(reasons[:3]) + (f" (+{len(reasons) - 3} more)" if len(reasons) > 3 else "")
        alt = f"{_short(e.get('alternative'))}" if e.get("alternative") else ""
        if e.get("migration"):
            txt = (txt + " | " if txt else "") + f"migration: {e['migration']}"
        data.append([_p(f"{e.get('vm')} ({e['power_state']})" if e.get("power_state") else e.get("vm")), _p(e.get("resource_group")), _p(_short(e.get("current_size"))),
                     _p(_short(e.get("target"))), _status_cell(e["status"]),
                     _p(_price_text(e) + (f" - EOL {_eol(e, 'current')['date']}" if _eol(e, "current") else ""),
                        ParagraphStyle("pr", parent=CELL, fontName="Helvetica-Bold",
                                       textColor=PRICE_COLOR.get(_price_label(e), DARK))),
                     _p(PATH_LABEL.get(e.get("path"), e.get("path")) if e.get("path") else ""), _p(txt), _p(alt)])
    fr = [0.12, 0.1, 0.08, 0.08, 0.1, 0.11, 0.11, 0.22, 0.08]
    t = Table(data, colWidths=[width * f for f in fr], repeatRows=1)
    t.setStyle(TableStyle(_table_style()))
    return [Paragraph("VM overview", H1), t]


def _vm_detail(e, width):
    st = e["status"]
    head = Table([[Paragraph(f"<b>{escape(str(e.get('vm')))}</b>  <font size=8 color='#555555'>"
                             f"{escape(str(e.get('resource_group') or ''))} / {escape(str(e.get('subscription_id') or ''))}"
                             f"</font>", BODY), _status_cell(st)]],
                 colWidths=[width - 90, 90])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.2,
                                                                         STATUS_COLOR.get(st, colors.grey))]))
    c, t = e.get("current_spec") or {}, e.get("target_spec") or {}

    def spec(x):
        return f"{x.get('vcpu', '?')} vCPU / {x.get('mem_gb', '?'):g} GiB" if x and x.get("vcpu") else "-"
    facts = [
        ["Current size", _short(e.get("current_size")), "Target size", _short(e.get("target"))],
        ["Power state", e.get("power_state") or "unknown", "", ""],
        ["Current spec", spec(c), "Target spec", spec(t)],
        ["OS", _os(e), "Path", PATH_LABEL.get(e.get("path"), e.get("path") or "-")],
        ["Generation", e.get("generation") or "?", "Security / controller",
         f"{e.get('security_type') or 'Standard'} / {e.get('controller') or '?'}"],
    ]
    if e.get("price_impact"):
        facts.append(["Price impact (Feb-2027)", _price_text(e), "Details", e["price_impact"].get("summary") or ""])
    if _eol(e, "current") or _eol(e, "target"):
        cur, tgt = _eol(e, "current"), _eol(e, "target")
        facts.append(["End of life (current)", cur["date"] if cur else "not announced",
                      "End of life (target)", tgt["date"] if tgt else "not announced"])
    if e.get("alternative"):
        facts.append(["Alternative", _short(e["alternative"]), "Why", e.get("alternative_reason") or ""])
    if e.get("migration"):
        facts.append(["Migration run", e["migration"], "", ""])
    ft = Table([[_p(a, ParagraphStyle("k", parent=CELL, textColor=colors.HexColor("#555555"))), _p(b),
                 _p(cc, ParagraphStyle("k2", parent=CELL, textColor=colors.HexColor("#555555"))), _p(d)]
                for a, b, cc, d in facts], colWidths=[width * f for f in (0.16, 0.30, 0.18, 0.36)])
    ft.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("BACKGROUND", (0, 0), (-1, -1), LIGHT), ("LINEBELOW", (0, 0), (-1, -1), 0.3, GRID),
                            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    parts = [head, Spacer(1, 3), ft]
    tags = (("blockers", "BLOCKER", STATUS_COLOR["NOT_FEASIBLE"]), ("actions", "ACTION", STATUS_COLOR["ACTION_REQUIRED"]),
            ("incomplete", "MISSING", STATUS_COLOR["INCOMPLETE"]), ("warnings", "WARNING", colors.HexColor("#b8860b")),
            ("info", "INFO", colors.HexColor("#4a6fa5")))
    rows = []
    for k, tag, col in tags:
        for i in e.get(k) or []:
            if i.get("code") == "PRICE_2027":
                continue  # already shown in the facts table
            rows.append((tag, col, i.get("code") or "", i.get("message") or ""))
    if rows:
        tt = Table([[Table([[Paragraph(tag, CELL_W)]], style=[("BACKGROUND", (0, 0), (-1, -1), col),
                                                             ("TOPPADDING", (0, 0), (-1, -1), 1),
                                                             ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]),
                     _p(code, ParagraphStyle("code", parent=CELL, fontName="Courier", fontSize=7)), _p(msg)]
                    for tag, col, code, msg in rows], colWidths=[width * 0.1, width * 0.2, width * 0.7])
        tt.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.3, GRID),
                                ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        parts += [Spacer(1, 3), tt]
    if e.get("plan") and st in ("GO", "ACTION_REQUIRED"):
        parts += [Spacer(1, 3), Paragraph("<b>Plan:</b> " + " &#8594; ".join(escape(s["id"]) for s in e["plan"]), SMALL)]
    return [CondPageBreak(60 * mm), KeepTogether(parts), Spacer(1, 10)]


def _impact_label(r):
    codes = (r.get("impact") or {}).get("codes") or []
    reg, leg = "REGIONAL_2027" in codes, "LEGACY_V1V2" in codes
    return "Regional + legacy" if reg and leg else "Regional increase" if reg else "v1/v2 legacy" if leg else "Not impacted"


PRICE_COLOR = {"Not impacted": colors.HexColor("#1e7e34"), "Regional increase": AZURE,
               "v1/v2 legacy": colors.HexColor("#d98200"), "Regional + legacy": colors.HexColor("#c00000"),
               "Unknown": colors.HexColor("#bbbbbb")}


def _eol(e, which):
    v = (e.get("end_of_life") or {}).get(which)
    return v if v and v.get("date") else None


def _price_label(e):
    p = e.get("price_impact")
    if not p:
        return "Unknown"
    return _impact_label({"impact": p})


def _price_text(e):
    p = e.get("price_impact")
    if not p:
        return "-"
    lab = _price_label(e)
    if p.get("regional"):
        lab += f" +{p.get('regional_pct')}%"
    if "REGIONAL_2027" in (p.get("target_codes") or []):
        lab += f" (target +{p.get('target_regional_pct')}%)"
    return lab


def _assessed_ids(entries):
    """Identities (resource id, or resource group + name) of the VMs that have an assessment."""
    ids = set()
    for e in entries or []:
        if e.get("status", NOT_ASSESSED) == NOT_ASSESSED:
            continue
        if e.get("resource_id"):
            ids.add(str(e["resource_id"]).lower())
        ids.add((str(e.get("resource_group") or "").lower(), str(e.get("vm") or "").lower()))
    return ids


def _is_assessed(r, ids):
    return str(r.get("id") or "").lower() in ids or \
        (str(r.get("resource_group") or "").lower(), str(r.get("name") or "").lower()) in ids


def _discovery_section(disc, width, assessed=None):
    """assessed: identities from _assessed_ids(); the disk effort is only reported for those VMs."""
    assessed = assessed or set()
    rows = disc.get("rows") or []
    s = disc.get("summary") or {}
    story = [Paragraph("Tenant discovery - Feb 2027 price impact", H1),
             Paragraph(f"{s.get('vms', len(rows))} VM(s) scanned in {len(disc.get('subscriptions') or []) or '?'} "
                       f"subscription(s); <b>{s.get('impacted', 0)}</b> impacted ({s.get('regional', 0)} by the regional "
                       f"increase, {s.get('legacy', 0)} by the v1/v2 legacy update, {s.get('both', 0)} by both); "
                       f"<b>{s.get('eol', 0)}</b> with an announced end of life ({s.get('eol_only', 0)} without price impact); "
                       f"<b>{s.get('modernize', s.get('impacted', 0))}</b> VM(s) to modernize. Power state: "
                       + (", ".join(f"{escape(str(k))} {v}" for k, v in sorted((s.get("by_power") or {}).items(), key=lambda x: -x[1])) or "-")
                       + ".", BODY),
             Spacer(1, 6)]
    cw = width / 2 - 10
    imp = Counter()
    for r in rows:
        if r.get("impacted"):
            imp[_impact_label(r)] += 1
        else:
            imp["Not impacted"] += 1
    imp_rows = [r for r in rows if r.get("modernize", r.get("impacted"))]
    eff = Counter(r.get("disk_effort") for r in imp_rows if r.get("disk_effort") and _is_assessed(r, assessed))
    if eff:
        second = pie_chart([(k, eff[k]) for k in EFFORT_COLOR if eff.get(k)], EFFORT_COLOR, w=cw, h=150,
                           title="Disk migration effort (assessed VMs to modernize)")
    else:
        second = pie_chart(sorted(Counter(r.get("power") or "unknown" for r in imp_rows).items(), key=lambda x: -x[1]),
                           {}, w=cw, h=150, title="Power state (VMs to modernize)")
    story.append(_grid([
        pie_chart(_counter_sorted(imp), PRICE_COLOR, w=cw, h=150, title="Price impact"),
        second,
        hbar_chart(sorted((s.get("by_region") or {}).items(), key=lambda x: -x[1]), w=cw, title="To modernize by region"),
        hbar_chart(sorted((s.get("by_series") or {}).items(), key=lambda x: -x[1])[:10], w=cw,
                   color=colors.HexColor("#8661c5"), title="To modernize by series"),
    ], width))
    if imp_rows:
        hdr = ["VM (state)", "Subscription / RG", "Region", "Size", "Impact / EOL", "Proposed targets", "Disks", "Effort"]
        data = [[_p(h, CELL_W) for h in hdr]]
        for r in imp_rows:
            tg = ", ".join(_short(t.get("size") if isinstance(t, dict) else t) for t in (r.get("targets") or [])[:3]) or (
                "no automatic proposal - see the retirement guide" if r.get("targets_note") else "")
            dk = "; ".join(f"{d.get('role')}: {d.get('sku') or '?'} {d.get('size_gb') or '?'}G" for d in r.get("disks") or [])
            data.append([_p(f"{r.get('name')} ({r.get('power') or 'unknown'})"), _p(f"{r.get('subscription')} / {r.get('resource_group')}"),
                         _p(r.get("location")), _p(_short(r.get("size"))),
                         _p(_impact_label(r) + (f" +{r['impact']['regional_pct']}%" if (r.get("impact") or {}).get("regional_pct") else "")
                            + (f" - EOL {r['eol']['date']}" if r.get("eol") else "")),
                         _p(tg), _p(dk), _p(r.get("disk_effort"), ParagraphStyle(
                             "eff", parent=CELL, fontName="Helvetica-Bold",
                             textColor=EFFORT_COLOR.get(r.get("disk_effort"), DARK))) if _is_assessed(r, assessed)
                         else _p("not assessed", ParagraphStyle("na", parent=CELL, textColor=colors.HexColor("#888888")))])
        t = Table(data, colWidths=[width * f for f in (0.12, 0.17, 0.09, 0.1, 0.14, 0.16, 0.15, 0.07)], repeatRows=1)
        t.setStyle(TableStyle(_table_style()))
        story += [Spacer(1, 8), Paragraph("VMs to modernize (price impact or end of life)", H2), t,
                  Paragraph("The disk migration effort is only reported for the VMs that have been assessed.", SMALL)]
    return story


# --------------------------------------------------------------------------- entry point
def build_pdf(assessments, out=None, rows=None, runs=None, discovery=None, meta=None) -> bytes:
    """Render the report.  Returns the PDF bytes and writes them to `out` (path) when given.

    assessments: list of assessment dicts, or {key: assessment} with rows={key: VmRow dict}
    discovery:   optional discovery result {"rows", "summary", "subscriptions"} (vmmig.discover)
    meta:        optional {"source": "...", "title": "..."}"""
    meta = meta or {}
    entries = normalize(assessments, rows, runs)
    s = stats(entries)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    buf = io.BytesIO()
    title = meta.get("title") or "VM migration assessment"
    doc = BaseDocTemplate(buf, pagesize=landscape(A4), title=title, author="vmmig",
                          leftMargin=12 * mm, rightMargin=12 * mm, topMargin=14 * mm, bottomMargin=12 * mm)
    doc._vmmig_meta = f"Generated {generated}" + (f"   |   Source: {meta['source']}" if meta.get("source") else "") + \
        f"   |   {s['total']} VM(s)"
    width = doc.width
    body = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="body")
    cover = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height - 64 * mm, id="cover")
    doc.addPageTemplates([PageTemplate("cover", [cover], onPage=_cover),
                          PageTemplate("body", [body], onPage=_decorate(title, generated))])

    warn = Table([[Paragraph(f"<b>{escape(WARNING_TITLE)}</b><br/>{escape(WARNING_TEXT)}", SMALL)]], colWidths=[width])
    warn.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fff4e5")),
                              ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#d98200")),
                              ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 6),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story = [NextPageTemplate("body")]
    story += _summary_section(entries, s, width)[:3]  # KPI cards on the cover
    story += [Paragraph("Scope", H2),
              Paragraph("This report summarises the pre-migration assessment of each VM against its requested target "
                        "size: feasibility verdict, migration path (in-place resize, rebuild, Gen1&#8594;Gen2 / NVMe "
                        "modernization), blockers, required actions and suggested alternatives.", BODY),
              Spacer(1, 6),
              Paragraph("<b>Verdicts</b>: <font color='#1e7e34'><b>Go</b></font> ready to migrate &#183; "
                        "<font color='#d98200'><b>Action required</b></font> preparation needed &#183; "
                        "<font color='#c00000'><b>Not feasible</b></font> target cannot be used &#183; "
                        "<font color='#7a3db8'><b>Incomplete</b></font> information missing &#183; "
                        "<font color='#888888'><b>Out of scope</b></font>", BODY),
              Spacer(1, 10), warn, PageBreak()]
    story += _summary_section(entries, s, width)[3:]
    story += [PageBreak()] + _vm_table(entries, width)
    assessed = [e for e in entries if e["status"] != NOT_ASSESSED]
    if assessed:
        story += [PageBreak(), Paragraph("VM details", H1)]
        order = {k: i for i, k in enumerate(STATUS_ORDER)}
        for e in sorted(assessed, key=lambda x: (order.get(x["status"], 99), str(x.get("vm")))):
            story += _vm_detail(e, width)
    if discovery and (discovery.get("rows") or discovery.get("summary")):
        story += [PageBreak()] + _discovery_section(discovery, width, _assessed_ids(entries))
    doc.build(story)
    data = buf.getvalue()
    if out:
        Path(out).write_bytes(data)
    return data


def load_assessments(paths) -> list[dict]:
    """Load assessments from JSON files (a list or a single dict) or directories (every assessment.json below)."""
    res = []
    for p in map(Path, paths):
        files = sorted(p.rglob("assessment.json")) if p.is_dir() else [p]
        for f in files:
            d = json.loads(f.read_text(encoding="utf-8"))
            res += d if isinstance(d, list) else [d]
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build the PDF assessment report from vmmig assessment results")
    ap.add_argument("inputs", nargs="+", help="assessment_report.json, assessment.json files or run directories")
    ap.add_argument("--out", default="vmmig_assessment.pdf")
    ap.add_argument("--discovery", help="optional discovery JSON (vmmig_cli discover --out x.json)")
    ap.add_argument("--title")
    a = ap.parse_args(argv)
    items = load_assessments(a.inputs)
    disc = json.loads(Path(a.discovery).read_text(encoding="utf-8")) if a.discovery else None
    build_pdf(items, a.out, discovery=disc, meta={"source": ", ".join(a.inputs), "title": a.title})
    print(f"PDF report: {a.out} ({len(items)} VM(s))")


if __name__ == "__main__":
    sys.exit(main())
