"""Backend PDF & Excel generation engine (ReportLab + OpenPyXL).

Generates all printable & downloadable documents server-side:
- General / Monthly Customer Bills (PDF pad format + Excel .xlsx)
- Single Engagement Customer Bill (PDF pad format)
- Staff Monthly Salary Slip / Payslip (PDF)
- Staff Attendance Statement (PDF)
- Client Payment Receipt (A5 Landscape PDF)
- Staff Salary Payout Voucher (A5 Landscape PDF)
- Staff Payment Statement (A4 Portrait PDF)
- Financial Reports Summary (PDF)
- Detailed Duty Ledger (PDF + Excel .xlsx)
- Branch-wise Available Staff Deployment Report (PDF)

All organization names, branch headers, phones, authorized signatures, and
bill/receipt numbers come dynamically from MongoDB — zero hardcoded details.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

import httpx
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, A5, landscape, portrait
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image as RLImage,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.utils.bill_number import format_bill_no
from app.utils.ist_time import IST, now_ist, parse_flexible_date, parse_hhmm

logger = logging.getLogger(__name__)

# Theme palette (clean printable corporate tones)
C_PRIMARY = colors.HexColor("#0f766e")
C_DARK_BLUE = colors.HexColor("#0b4a8b")
C_INDIGO = colors.HexColor("#4338ca")
C_SLATE = colors.HexColor("#1e293b")
C_MUTED = colors.HexColor("#64748b")
C_ROSE = colors.HexColor("#be123c")
C_AMBER = colors.HexColor("#b45309")
C_LIGHT_BG = colors.HexColor("#f8fafc")
C_ALT_ROW = colors.HexColor("#f1f5f9")
C_MINT_BG = colors.HexColor("#ecfdf5")
C_GREEN_BG = colors.HexColor("#dcfce7")
C_AMBER_BG = colors.HexColor("#fef3c7")
C_ROSE_BG = colors.HexColor("#ffe4e6")
C_INDIGO_BG = colors.HexColor("#eef2ff")
C_BORDER = colors.HexColor("#cbd5e1")
C_BLACK = colors.HexColor("#111111")

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_LOCAL_LOGO_PATH = _ASSETS_DIR / "ssn-logo.png"

# Short-lived in-memory cache for remote logo / signature bytes so repeated prints are instant
_IMAGE_CACHE: Dict[str, Tuple[float, bytes]] = {}
_IMAGE_CACHE_TTL = 300.0


def format_inr(n: Optional[float | int]) -> str:
    """Format an integer/number with Indian-style grouping and 'Rs ' prefix."""
    if n is None:
        return "Rs 0"
    val = int(round(float(n)))
    neg = val < 0
    s = str(abs(val))
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        parts = []
        while len(rest) > 2:
            parts.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.insert(0, rest)
        formatted = ",".join(parts) + "," + last3
    else:
        formatted = s
    return f"{'-' if neg else ''}Rs {formatted}"


def format_slash_date(d: Any) -> str:
    """Format date/datetime/ISO string to DD/MM/YYYY."""
    if not d:
        return "—"
    parsed = parse_flexible_date(d)
    if parsed:
        return parsed.strftime("%d/%m/%Y")
    return str(d)


def format_time_12h(hhmm: Optional[str]) -> str:
    if not hhmm:
        return ""
    t = parse_hhmm(hhmm)
    if t is None:
        return str(hhmm)
    suffix = "AM" if t.hour < 12 else "PM"
    h12 = t.hour % 12 or 12
    return f"{h12:02d}:{t.minute:02d} {suffix}"


def format_date_with_time(date_val: Any, time_val: Optional[str] = None) -> str:
    d_str = format_slash_date(date_val)
    t_str = format_time_12h(time_val)
    return f"{d_str} ({t_str})" if t_str else d_str


def month_label(ym: str) -> str:
    try:
        y_s, m_s = ym.split("-")[:2]
        d = dt.date(int(y_s), int(m_s), 1)
        return d.strftime("%B %Y")
    except Exception:
        return ym


def weekday_short(d_val: Any) -> str:
    parsed = parse_flexible_date(d_val)
    if not parsed:
        return ""
    return parsed.strftime("%a")


async def get_org_context() -> dict:
    """Fetch live WebsiteSettings (name, tagline, phone, address, logo, signature) dynamically from DB."""
    from app.models.settings import WebsiteSettings

    ws = await WebsiteSettings.find_one({})
    sig_url = ws.authorized_signature.url if (ws and ws.authorized_signature) else None
    logo_url = ws.logo.url if (ws and ws.logo) else None
    return {
        "org_name": (ws.website_name if ws and ws.website_name else "Srikrishna Seva Niketan").strip(),
        "tagline": (ws.tagline if ws and ws.tagline else "Nursing & Home Health Care").strip(),
        "phone": (ws.phone if ws and ws.phone else "").strip(),
        "address": (ws.address if ws and ws.address else "").strip(),
        "logo_url": logo_url,
        "signature_url": sig_url,
    }


async def _fetch_image_bytes(url: Optional[str]) -> Optional[bytes]:
    if not url:
        return None
    now = time.time()
    cached = _IMAGE_CACHE.get(url)
    if cached and (now - cached[0]) < _IMAGE_CACHE_TTL:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code == 200 and resp.content:
                # Convert to clean PNG bytes via PIL so ReportLab handles WEBP/RGBA/JPEG cleanly
                img = PILImage.open(io.BytesIO(resp.content)).convert("RGBA")
                # Composite onto white background to avoid alpha inversion in PDF viewers
                bg = PILImage.new("RGBA", img.size, (255, 255, 255, 255))
                bg.paste(img, (0, 0), img)
                out = io.BytesIO()
                bg.convert("RGB").save(out, format="PNG")
                data = out.getvalue()
                _IMAGE_CACHE[url] = (now, data)
                return data
    except Exception as exc:
        logger.debug("Could not fetch image %s for PDF: %s", url, exc)
    return None


def _local_logo_bytes() -> Optional[bytes]:
    if _LOCAL_LOGO_PATH.exists():
        try:
            return _LOCAL_LOGO_PATH.read_bytes()
        except Exception:
            return None
    return None


def _rl_image(img_bytes: Optional[bytes], max_w: float, max_h: float) -> Optional[RLImage]:
    if not img_bytes:
        return None
    try:
        pil = PILImage.open(io.BytesIO(img_bytes))
        w, h = pil.size
        if w <= 0 or h <= 0:
            return None
        scale = min(max_w / w, max_h / h)
        return RLImage(io.BytesIO(img_bytes), width=w * scale, height=h * scale)
    except Exception:
        return None


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), style)


def _pr(html_text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(html_text, style)


def _styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()["Normal"]
    return {
        "normal": ParagraphStyle("doc_normal", parent=base, fontName="Helvetica", fontSize=8.5, leading=11, textColor=C_SLATE),
        "small": ParagraphStyle("doc_small", parent=base, fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=C_SLATE),
        "muted": ParagraphStyle("doc_muted", parent=base, fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=C_MUTED),
        "bold": ParagraphStyle("doc_bold", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=C_SLATE),
        "bold_sm": ParagraphStyle("doc_bold_sm", parent=base, fontName="Helvetica-Bold", fontSize=7.5, leading=9.5, textColor=C_SLATE),
        "right": ParagraphStyle("doc_right", parent=base, fontName="Helvetica", fontSize=8.5, leading=11, textColor=C_SLATE, alignment=TA_RIGHT),
        "right_bold": ParagraphStyle("doc_right_bold", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=C_SLATE, alignment=TA_RIGHT),
        "center": ParagraphStyle("doc_center", parent=base, fontName="Helvetica", fontSize=8.5, leading=11, textColor=C_SLATE, alignment=TA_CENTER),
        "center_bold": ParagraphStyle("doc_center_bold", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=C_SLATE, alignment=TA_CENTER),
        "th": ParagraphStyle("doc_th", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.white, alignment=TA_LEFT),
        "th_c": ParagraphStyle("doc_th_c", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.white, alignment=TA_CENTER),
        "th_r": ParagraphStyle("doc_th_r", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.white, alignment=TA_RIGHT),
        "rose_bold": ParagraphStyle("doc_rose_bold", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=C_ROSE),
        "amber_bold": ParagraphStyle("doc_amber_bold", parent=base, fontName="Helvetica-Bold", fontSize=7.5, leading=9.5, textColor=C_AMBER),
        "pad_title": ParagraphStyle("pad_title", parent=base, fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=C_BLACK, alignment=TA_CENTER),
        "pad_sub": ParagraphStyle("pad_sub", parent=base, fontName="Helvetica-Bold", fontSize=9.5, leading=12, textColor=C_BLACK, alignment=TA_CENTER),
        "pad_cell": ParagraphStyle("pad_cell", parent=base, fontName="Helvetica", fontSize=8.5, leading=11.5, textColor=C_BLACK),
        "pad_th_l": ParagraphStyle("pad_th_l", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=C_BLACK, alignment=TA_LEFT),
        "pad_th_c": ParagraphStyle("pad_th_c", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=C_BLACK, alignment=TA_CENTER),
    }


def _draw_banner_canvas(
    canvas,
    doc,
    *,
    org_name: str,
    subtitle: str,
    right_title: str,
    right_sub: str = "",
    banner_color=C_PRIMARY,
    footer_text: str = "",
):
    """Draw solid top banner + clean page footer on every page."""
    w, h = doc.pagesize
    canvas.saveState()
    banner_h = 46
    canvas.setFillColor(banner_color)
    canvas.rect(0, h - banner_h, w, banner_h, stroke=0, fill=1)

    canvas.setFillColor(colors.white)
    canvas.setFont("Helvetica-Bold", 14)
    canvas.drawString(doc.leftMargin, h - 22, org_name.upper())
    canvas.setFont("Helvetica", 8.5)
    canvas.setFillColor(colors.HexColor("#e2e8f0"))
    canvas.drawString(doc.leftMargin, h - 36, subtitle)

    canvas.setFillColor(colors.white)
    canvas.setFont("Helvetica-Bold", 11)
    canvas.drawRightString(w - doc.rightMargin, h - 22, right_title)
    if right_sub:
        canvas.setFont("Helvetica", 8.5)
        canvas.setFillColor(colors.HexColor("#e2e8f0"))
        canvas.drawRightString(w - doc.rightMargin, h - 36, right_sub)

    # Footer
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(colors.HexColor("#94a3b8"))
    foot = footer_text or f"Page {canvas.getPageNumber()}   |   {org_name}   |   Confidential"
    if not footer_text:
        pass
    else:
        foot = f"Page {canvas.getPageNumber()}   |   {footer_text}"
    canvas.drawCentredString(w / 2.0, 14, foot)
    canvas.restoreState()


def _line_item_timing(li: dict) -> str:
    if li.get("shift") == "custom" and li.get("shift_label"):
        return str(li["shift_label"])
    st = li.get("start_time")
    et = li.get("end_time")
    if st and et:
        return f"{format_time_12h(st)} - {format_time_12h(et)}"
    if st:
        return f"From {format_time_12h(st)}"
    if li.get("shift_label"):
        return str(li["shift_label"])
    mapping = {
        "full_24h": "Round-the-clock (24 Hours)",
        "day": "08:00 AM - 08:00 PM (12 Hours)",
        "night": "08:00 PM - 08:00 AM (12 Hours)",
        "morning": "07:00 AM - 03:00 PM (8 Hours)",
    }
    return mapping.get(str(li.get("shift") or ""), "Standard Hours")


def _line_item_role(li: dict) -> str:
    cat = (li.get("employee_category") or "").strip()
    if cat:
        return cat.capitalize()
    return "Aaya / Attendant" if li.get("shift") == "full_24h" else "Care Staff"


def _shift_title(shift_val: Optional[str], fallback: Optional[str] = None) -> str:
    titles = {
        "morning": "Morning",
        "day": "Day",
        "night": "Night",
        "full_24h": "24 Hours",
        "custom": "Custom",
    }
    return titles.get(str(shift_val or ""), fallback or str(shift_val or ""))


# ---------------------------------------------------------------------------
# 1. General / Monthly / Single-Engagement Official Pad Bill PDF
# ---------------------------------------------------------------------------


async def render_general_bill_pdf(
    bills: Sequence[dict],
    org: Optional[dict] = None,
    bill_date: Optional[dt.date] = None,
) -> bytes:
    """Render 1 or more consolidated customer bills in the official agency bill-pad PDF format."""
    if org is None:
        org = await get_org_context()

    logo_bytes = _local_logo_bytes() or await _fetch_image_bytes(org.get("logo_url"))
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()
    today_str = format_slash_date(bill_date or now_ist().date())

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=26 * mm,
        rightMargin=26 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title=f"Bill - {org['org_name']}",
    )

    story: List[Any] = []
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    for b_idx, bill in enumerate(bills):
        if b_idx > 0:
            story.append(PageBreak())

        org_upper = org["org_name"].upper()
        city_part = (bill.get("branch_city") or bill.get("location_name") or "").strip().upper()
        pin_part = (bill.get("branch_pincode") or "").strip()
        header_line = " * ".join(p for p in (city_part, pin_part) if p)
        mob = (bill.get("branch_phone") or org.get("phone") or "").strip()

        # Header with Logo + Title
        logo_flow = _rl_image(logo_bytes, 14 * mm, 14 * mm) or Spacer(14 * mm, 14 * mm)
        center_html = f"<u><b><font size='10'>BILL</font></b></u><br/><font size='15'><b>{escape(org_upper)}</b></font>"
        if header_line:
            center_html += f"<br/><font size='9'><b>{escape(header_line)}</b></font>"
        if mob:
            center_html += f"<br/><font size='9'><b>Mob.: {escape(mob)}</b></font>"

        hdr_tbl = Table(
            [[logo_flow, _pr(center_html, ParagraphStyle("hc", parent=st["pad_sub"], alignment=TA_CENTER, leading=14)), Spacer(14 * mm, 14 * mm)]],
            colWidths=[16 * mm, avail_w - 32 * mm, 16 * mm],
        )
        hdr_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        story.append(hdr_tbl)
        story.append(Spacer(1, 5 * mm))

        bill_no_str = bill.get("bill_no_formatted") or format_bill_no(bill.get("bill_no")) or "—"
        meta_tbl = Table(
            [
                [
                    _pr(f"No. &ndash; <b>{escape(str(bill_no_str))}</b>", st["pad_cell"]),
                    _pr(f"Date &nbsp; <b>{escape(today_str)}</b>", ParagraphStyle("dr", parent=st["pad_cell"], alignment=TA_RIGHT)),
                ]
            ],
            colWidths=[avail_w * 0.55, avail_w * 0.45],
        )
        meta_tbl.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        story.append(meta_tbl)

        cust_name = escape(str(bill.get("customer_name") or ""))
        cust_addr = escape(str(bill.get("customer_address") or "—"))
        story.append(_pr(f"Name &nbsp; <b>{cust_name}</b>", st["pad_cell"]))
        story.append(Spacer(1, 1.5 * mm))
        story.append(_pr(f"Address &nbsp; <b>{cust_addr}</b>", st["pad_cell"]))
        story.append(Spacer(1, 4 * mm))

        # Itemized table
        line_items = bill.get("line_items") or []
        col_w = [avail_w * 0.52, avail_w * 0.11, avail_w * 0.17, avail_w * 0.20]
        rows: List[List[Any]] = [
            [
                _p("Description / Care Duty Details", st["pad_th_l"]),
                _p("Day", st["pad_th_c"]),
                _p("Rate (Rs/day)", st["pad_th_c"]),
                _p("Amount (Rs)", st["pad_th_c"]),
            ]
        ]

        for idx, item in enumerate(line_items):
            emp_name = item.get("employee_name") or bill.get("employee_name") or "Care Staff"
            role = _line_item_role(item)
            prefix = f"{idx + 1}. " if len(line_items) > 1 else ""
            from_t = item.get("from_time") or item.get("start_time")
            to_t = item.get("to_time") if item.get("to_time") is not None else (None if item.get("is_ongoing") else item.get("end_time"))
            date_range_str = f"{format_date_with_time(item.get('from'), from_t)} &rarr; {format_date_with_time(item.get('to'), to_t)}"
            if item.get("is_ongoing"):
                date_range_str += " (Ongoing)"

            desc_html = f"<b>{escape(prefix + str(emp_name))}</b> <font size='7.5' color='#475569'>({escape(role)})</font>"
            desc_html += f"<br/><font size='7.5'><b>Dates:</b> {date_range_str}</font>"

            orig_start = item.get("assignment_start_date")
            if orig_start and str(orig_start) < str(item.get("from") or ""):
                desc_html += f"<br/><font size='7' color='#475569'><b>Duty Started:</b> {escape(format_date_with_time(orig_start, item.get('assignment_start_time')))}</font>"

            timing = _line_item_timing(item)
            s_title = _shift_title(item.get("shift"), item.get("shift_label"))
            shift_part = f" <font color='#64748b'>({escape(s_title)})</font>" if s_title else ""
            desc_html += f"<br/><font size='7.5'><b>Timing:</b> {escape(timing)}{shift_part}</font>"

            note_txt: Optional[str] = None
            if item.get("replaced_by_employee_name"):
                nxt = item["replaced_by_employee_name"]
                h_date = item.get("assignment_end_date") or item.get("to")
                h_time = item.get("assignment_end_time") or item.get("to_time") or item.get("end_time")
                h_when = format_date_with_time(h_date, h_time)
                reason = f" — Reason: {item['replacement_reason']}" if item.get("replacement_reason") else ""
                note_txt = f"Replaced by {nxt} on {h_when}{reason}"
            elif item.get("is_replacement"):
                prev = item.get("replacement_for_employee_name") or "previous staff"
                h_date = item.get("assignment_start_date") or item.get("from")
                h_time = item.get("assignment_start_time") or from_t
                h_when = format_date_with_time(h_date, h_time)
                reason = f" — Reason: {item['replacement_reason']}" if item.get("replacement_reason") else ""
                note_txt = f"Replacement for {prev} from {h_when}{reason}"

            if note_txt:
                desc_html += f"<br/><font size='7' color='#92400e'><b>* {escape(note_txt)}</b></font>"

            days_val = item.get("days", 0)
            days_str = str(int(days_val)) if float(days_val).is_integer() else str(days_val)
            rate_val = int(round(item.get("daily_rate") or 0))
            amt_val = int(round(item.get("amount") or 0))

            rows.append(
                [
                    _pr(desc_html, ParagraphStyle("li", parent=st["pad_cell"], fontSize=8.5, leading=11)),
                    _p(days_str, ParagraphStyle("dc", parent=st["pad_cell"], fontName="Helvetica-Bold", alignment=TA_CENTER)),
                    _p(f"{rate_val:,}" if rate_val > 0 else "—", ParagraphStyle("rc", parent=st["pad_cell"], fontName="Helvetica-Bold", alignment=TA_CENTER)),
                    _p(f"{amt_val:,}", ParagraphStyle("ac", parent=st["pad_cell"], fontName="Helvetica-Bold", alignment=TA_CENTER)),
                ]
            )

        # Preserve authentic pad look with spacer rows when fewer than 3 line items
        for _ in range(max(0, 3 - len(line_items))):
            rows.append([Spacer(1, 9 * mm), "", "", ""])

        tot_days = bill.get("total_days", 0)
        tot_days_str = str(int(tot_days)) if float(tot_days).is_integer() else str(tot_days)
        tot_amt = int(round(bill.get("total_amount") or 0))
        rows.append(
            [
                _p("TOTAL", ParagraphStyle("tl", parent=st["pad_th_l"], alignment=TA_RIGHT, fontSize=9.5)),
                _p(tot_days_str, ParagraphStyle("td", parent=st["pad_th_c"], fontSize=9.5)),
                _p("—", ParagraphStyle("tr", parent=st["pad_th_c"], textColor=C_MUTED)),
                _p(f"{tot_amt:,}", ParagraphStyle("ta", parent=st["pad_th_c"], fontSize=10)),
            ]
        )

        tbl = Table(rows, colWidths=col_w, repeatRows=1)
        total_row_idx = len(rows) - 1
        tbl.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.8, C_BLACK),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f8fafc")),
                    ("BACKGROUND", (0, total_row_idx), (-1, total_row_idx), colors.HexColor("#f1f5f9")),
                    ("VALIGN", (0, 0), (0, -1), "TOP"),
                    ("VALIGN", (1, 1), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(tbl)
        story.append(Spacer(1, 14 * mm))

        # Footer signatures
        sig_flow = _rl_image(sig_bytes, 36 * mm, 12 * mm) or Spacer(36 * mm, 12 * mm)
        right_sig = Table(
            [
                [_pr(f"<b>For : {escape(org_upper)}</b>", ParagraphStyle("rs", parent=st["pad_cell"], alignment=TA_RIGHT, fontSize=8.5))],
                [sig_flow],
            ],
            colWidths=[avail_w * 0.45],
        )
        right_sig.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 2),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ]
            )
        )
        sig_row = Table(
            [
                [_pr("<b>Signature of client</b>", ParagraphStyle("ls", parent=st["pad_cell"], fontSize=8.5)), right_sig]
            ],
            colWidths=[avail_w * 0.55, avail_w * 0.45],
        )
        sig_row.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        story.append(sig_row)

    doc.build(story)
    return buf.getvalue()


def render_general_bill_excel(period_label: str, bills: Sequence[dict]) -> bytes:
    """Build 2-sheet Excel workbook (.xlsx) for General / Monthly bills."""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Customer Bills Summary"

    hdr_fill = PatternFill("solid", fgColor="0F766E")
    hdr_font = Font(bold=True, color="FFFFFF", size=10)
    bold_font = Font(bold=True, size=10)

    headers1 = [
        "Sl No",
        "Bill No",
        "Period",
        "Customer / Patient Name",
        "Customer Phone",
        "Customer Address",
        "Branch",
        "Assigned Attendant(s)",
        "Total Days",
        "Total Bill (INR)",
        "Paid (INR)",
        "Outstanding (INR)",
        "Status",
    ]
    ws1.append(headers1)
    for c_idx in range(1, len(headers1) + 1):
        cell = ws1.cell(row=1, column=c_idx)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for idx, b in enumerate(bills, start=1):
        bill_no_str = b.get("bill_no_formatted") or format_bill_no(b.get("bill_no")) or "(unissued)"
        phones = " / ".join(p for p in (b.get("customer_phone"), b.get("customer_alt_phone")) if p)
        ws1.append(
            [
                idx,
                bill_no_str,
                period_label,
                b.get("customer_name") or "",
                phones,
                b.get("customer_address") or "",
                b.get("location_name") or "",
                b.get("employee_name") or "",
                b.get("total_days") or 0,
                b.get("total_amount") or 0,
                b.get("paid_amount") or 0,
                b.get("outstanding_amount") if b.get("outstanding_amount") is not None else (b.get("total_amount") or 0),
                "Billed" if b.get("bill_no") is not None else "Draft",
            ]
        )

    widths1 = [7, 12, 18, 25, 20, 32, 16, 28, 12, 16, 14, 16, 12]
    for i, w in enumerate(widths1, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    ws2 = wb.create_sheet("Staff Duty Breakdown")
    headers2 = [
        "Sl No",
        "Bill No",
        "Period",
        "Customer Name",
        "Attendant / Staff Name",
        "Staff Code",
        "Shift",
        "Duty From",
        "Duty To",
        "Days Worked",
        "Daily Rate (INR)",
        "Amount (INR)",
        "Customer Period Total (INR)",
        "Replacement / Handover Note",
        "Branch",
    ]
    ws2.append(headers2)
    for c_idx in range(1, len(headers2) + 1):
        cell = ws2.cell(row=1, column=c_idx)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    row_idx = 1
    for b in bills:
        bill_no_str = b.get("bill_no_formatted") or format_bill_no(b.get("bill_no")) or "(unissued)"
        for li in b.get("line_items") or []:
            from_t = li.get("from_time") or li.get("start_time")
            to_t = li.get("to_time") if li.get("to_time") is not None else (None if li.get("is_ongoing") else li.get("end_time"))
            duty_to_str = format_date_with_time(li.get("to"), to_t)
            if li.get("is_ongoing"):
                duty_to_str += " (Ongoing)"
            note_txt = ""
            if li.get("replaced_by_employee_name"):
                h_when = format_date_with_time(
                    li.get("assignment_end_date") or li.get("to"),
                    li.get("assignment_end_time") or li.get("to_time") or li.get("end_time"),
                )
                note_txt = f"Replaced by {li['replaced_by_employee_name']} on {h_when}"
                if li.get("replacement_reason"):
                    note_txt += f" ({li['replacement_reason']})"
            elif li.get("is_replacement"):
                h_when = format_date_with_time(
                    li.get("assignment_start_date") or li.get("from"),
                    li.get("assignment_start_time") or from_t,
                )
                note_txt = f"Replacement for {li.get('replacement_for_employee_name') or 'previous staff'} from {h_when}"
                if li.get("replacement_reason"):
                    note_txt += f" ({li['replacement_reason']})"

            ws2.append(
                [
                    row_idx,
                    bill_no_str,
                    period_label,
                    b.get("customer_name") or "",
                    li.get("employee_name") or b.get("employee_name") or "",
                    li.get("employee_code") or "",
                    li.get("shift_label") or "",
                    format_date_with_time(li.get("from"), from_t),
                    duty_to_str,
                    li.get("days") or 0,
                    li.get("daily_rate") or 0,
                    li.get("amount") or 0,
                    b.get("total_amount") or 0,
                    note_txt,
                    b.get("location_name") or "",
                ]
            )
            row_idx += 1

    widths2 = [7, 12, 18, 24, 22, 14, 20, 20, 22, 12, 15, 14, 24, 38, 16]
    for i, w in enumerate(widths2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w

    for ws in (ws1, ws2):
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF", size=10)
        ws.freeze_panes = "A2"

    # Bold total summary row at bottom of Sheet 1
    if bills:
        tot_r = len(bills) + 2
        ws1.cell(row=tot_r, column=8, value="TOTAL").font = bold_font
        ws1.cell(row=tot_r, column=9, value=round(sum(b.get("total_days") or 0 for b in bills), 2)).font = bold_font
        ws1.cell(row=tot_r, column=10, value=sum(b.get("total_amount") or 0 for b in bills)).font = bold_font
        ws1.cell(row=tot_r, column=11, value=sum(b.get("paid_amount") or 0 for b in bills)).font = bold_font
        ws1.cell(row=tot_r, column=12, value=sum(b.get("outstanding_amount") or 0 for b in bills)).font = bold_font

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# 2. Staff Monthly Payslip & Attendance Statement PDFs
# ---------------------------------------------------------------------------


def _shift_display_for_day(d: dict) -> str:
    sh = d.get("shift")
    status = d.get("status")
    if not sh:
        return ""
    if status in ("off", "leave", "absent"):
        return {"off": "Off", "leave": "Off", "absent": "Absent"}.get(status, "")
    title = {
        "morning": "Morning",
        "day": "Day Shift",
        "night": "Night Shift",
        "full_24h": "24 Hours",
        "custom": "Custom",
    }.get(str(sh), str(sh))

    wins = d.get("shift_windows")
    if wins:
        parts = []
        for w in wins:
            s_t = format_time_12h(w.get("start"))
            e_t = format_time_12h(w.get("end"))
            if s_t or e_t:
                parts.append(f"{s_t or '?'} - {e_t or '?'}")
        if parts:
            return f"{title} ({', '.join(parts)})"

    st_t = d.get("start_time")
    et_t = d.get("end_time")
    if st_t or et_t:
        return f"{title} ({format_time_12h(st_t) or '?'} - {format_time_12h(et_t) or '?'})"
    default_map = {
        "morning": "Morning (07:00 AM - 03:00 PM)",
        "day": "Day Shift (08:00 AM - 08:00 PM)",
        "night": "Night Shift (08:00 PM - 08:00 AM)",
        "full_24h": "24h (Round-the-clock)",
        "custom": "Custom",
    }
    return default_map.get(str(sh), str(sh))


async def render_payslip_pdf(slip: dict, org: Optional[dict] = None) -> bytes:
    """Render monthly/date-range Staff Salary Slip PDF."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    emp = slip["employee"]
    period = slip["period"]
    s = slip["summary"]
    days_rows = slip.get("days") or []

    p_start = period.get("start") or ""
    p_end = period.get("end") or ""
    p_month = period.get("month") or ""
    period_label = (
        month_label(p_month)
        if p_start == f"{p_month}-01" and p_end.startswith(p_month)
        else f"{format_slash_date(p_start)} - {format_slash_date(p_end)}"
    )

    eff_rate = emp.get("daily_rate")
    if not eff_rate and (s.get("payable_days") or 0) > 0 and (s.get("gross_pay") or 0) > 0:
        eff_rate = round(s["gross_pay"] / s["payable_days"])

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Payslip - {emp.get('name', 'Staff')}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Salary Slip",
            right_title=period_label,
            banner_color=C_PRIMARY,
            footer_text=f"{org['org_name']}   |   Confidential",
        )

    story: List[Any] = []
    meta_tbl = Table(
        [
            [
                _pr(f"<font size='12'><b>{escape(emp.get('name', ''))}</b></font><br/><font size='8' color='#64748b'>{escape(str(emp.get('code') or ''))}  &middot;  {escape(str(emp.get('category') or 'Staff'))}</font>", st["normal"]),
                _pr(f"<font size='8' color='#64748b'>Generated: {escape(format_slash_date(now_ist().date()))}<br/>Daily rate: {escape(format_inr(eff_rate) + '/day' if eff_rate else '—')}</font>", st["right"]),
            ]
        ],
        colWidths=[avail_w * 0.62, avail_w * 0.38],
    )
    meta_tbl.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(meta_tbl)
    story.append(Spacer(1, 3 * mm))

    # Summary table
    sum_tbl = Table(
        [
            [_p(h, st["th_c"]) for h in ("Days Worked", "Present (days)", "Shifts", "Half", "Absent", "Off Days", "Payable Days")],
            [
                _p(str(s.get("worked_days", 0)), st["center"]),
                _p(str(s.get("present_days", 0)), st["center"]),
                _p(str(s.get("total_shifts", s.get("present_days", 0))), st["center"]),
                _p(str(s.get("half_days", 0)), st["center"]),
                _p(str(s.get("absent_days", 0)), ParagraphStyle("ab", parent=st["center_bold"], textColor=C_ROSE)),
                _p(str((s.get("off_days") or 0) + (s.get("leave_days") or 0)), st["center"]),
                _p(str(s.get("payable_days", 0)), st["center_bold"]),
            ],
        ],
        colWidths=[avail_w / 7.0] * 7,
    )
    sum_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, C_BORDER),
                ("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(sum_tbl)
    story.append(Spacer(1, 2.5 * mm))

    # Shift breakdown table
    bs = s.get("by_shift") or {}
    sh_tbl = Table(
        [
            [_p(h, st["th_c"]) for h in ("Morning", "Day", "Night", "24h", "Custom", "Per Day Salary", "Deduction")],
            [
                _p(str(bs.get("morning", 0)), st["center"]),
                _p(str(bs.get("day", 0)), st["center"]),
                _p(str(bs.get("night", 0)), st["center"]),
                _p(str(bs.get("full_24h", 0)), st["center"]),
                _p(str(bs.get("custom", 0)), st["center"]),
                _p(format_inr(eff_rate) if eff_rate else "—", st["center"]),
                _p(format_inr(s.get("leave_deduction", 0)), ParagraphStyle("ded", parent=st["center"], textColor=C_ROSE)),
            ],
        ],
        colWidths=[avail_w / 7.0] * 7,
    )
    sh_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, C_BORDER),
                ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(sh_tbl)
    story.append(Spacer(1, 3 * mm))

    # Net payable banner
    net_pay = int(s.get("net_payable") or 0)
    paid_amt = int(s.get("paid_amount") or 0)
    rem_amt = int(s.get("remaining_amount") if s.get("remaining_amount") is not None else max(0, net_pay - paid_amt))
    is_paid_full = net_pay > 0 and rem_amt == 0
    is_partial = paid_amt > 0 and rem_amt > 0

    banner_bg = C_GREEN_BG if is_paid_full else (C_AMBER_BG if is_partial else C_MINT_BG)
    amt_color = "#0f766e" if not is_partial else "#b45309"
    status_lbl = "SALARY STATUS: PAID IN FULL" if is_paid_full else ("SALARY STATUS: PARTIAL PAYMENT" if is_partial else "NET PAYABLE SALARY")
    right_lbl = f"Rs 0 Due (Paid {format_inr(paid_amt)})" if is_paid_full else (f"{format_inr(rem_amt)} Balance Due" if is_partial else format_inr(net_pay))

    left_html = f"<b>{status_lbl}</b>"
    if paid_amt > 0:
        left_html += f"<br/><font size='7.5' color='#64748b'>Total Earned: {format_inr(net_pay)}  |  Paid: {format_inr(paid_amt)}  |  Balance Remaining: {format_inr(rem_amt)}</font>"

    net_tbl = Table(
        [[_pr(left_html, st["normal"]), _pr(f"<font size='13' color='{amt_color}'><b>{escape(right_lbl)}</b></font>", st["right_bold"])]],
        colWidths=[avail_w * 0.62, avail_w * 0.38],
    )
    net_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), banner_bg),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(net_tbl)
    story.append(Spacer(1, 3 * mm))

    # Day-by-day table
    status_lbls = {"present": "Present", "half_day": "Half day", "absent": "Absent", "leave": "Off", "off": "Off", "unmarked": "—"}
    day_cols = [avail_w * 0.12, avail_w * 0.06, avail_w * 0.09, avail_w * 0.31, avail_w * 0.18, avail_w * 0.11, avail_w * 0.13]
    day_data: List[List[Any]] = [
        [_p("Date", st["th"]), _p("Day", st["th"]), _p("Status", st["th"]), _p("Duty Timing & Shift", st["th"]), _p("Customer", st["th"]), _p("Daily Rate", st["th_r"]), _p("Payable Amt", st["th_r"])]
    ]
    absent_row_indices = []
    for d in days_rows:
        d_str = str(d.get("date") or "")
        st_val = str(d.get("status") or "unmarked")
        cell_st = st["rose_bold"] if st_val == "absent" else st["small"]
        if st_val == "absent":
            absent_row_indices.append(len(day_data))
        day_data.append(
            [
                _p(d_str, cell_st),
                _p(weekday_short(d_str), cell_st),
                _p(status_lbls.get(st_val, st_val), cell_st),
                _p(_shift_display_for_day(d), cell_st),
                _p(str(d.get("customer_name") or ""), cell_st),
                _p(format_inr(d.get("pay_rate")) if d.get("pay_rate") else "—", ParagraphStyle("dr", parent=st["small"], alignment=TA_RIGHT)),
                _p(format_inr(d.get("amount")) if d.get("amount") else "—", ParagraphStyle("da", parent=st["bold_sm"], alignment=TA_RIGHT)),
            ]
        )

    # Foot totals
    foot_start = len(day_data)
    day_data.append([_p("Total Gross Pay", st["right_bold"]), "", "", "", "", "", _p(format_inr(s.get("gross_pay", 0)), st["right_bold"])])
    day_data.append([_p("Amount Paid", ParagraphStyle("ap", parent=st["right_bold"], textColor=C_PRIMARY)), "", "", "", "", "", _p(format_inr(paid_amt), ParagraphStyle("apv", parent=st["right_bold"], textColor=C_PRIMARY))])
    rem_txt = "Balance Remaining (PAID IN FULL)" if is_paid_full else ("Balance Remaining (PARTIAL)" if is_partial else "Balance Remaining (PENDING)")
    rem_col = C_PRIMARY if is_paid_full else (C_AMBER if is_partial else C_ROSE)
    day_data.append([_p(rem_txt, ParagraphStyle("rb", parent=st["right_bold"], textColor=rem_col)), "", "", "", "", "", _p(f"{format_inr(0)} (Settled)" if is_paid_full else format_inr(rem_amt), ParagraphStyle("rbv", parent=st["right_bold"], textColor=rem_col))])

    day_tbl = Table(day_data, colWidths=day_cols, repeatRows=1)
    t_style = [
        ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
        ("ROWBACKGROUNDS", (0, 1), (-1, foot_start - 1), [colors.white, C_LIGHT_BG]),
        ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("SPAN", (0, foot_start), (5, foot_start)),
        ("BACKGROUND", (0, foot_start), (-1, foot_start), C_ALT_ROW),
        ("SPAN", (0, foot_start + 1), (5, foot_start + 1)),
        ("BACKGROUND", (0, foot_start + 1), (-1, foot_start + 1), C_MINT_BG),
        ("SPAN", (0, foot_start + 2), (5, foot_start + 2)),
        ("BACKGROUND", (0, foot_start + 2), (-1, foot_start + 2), C_GREEN_BG if is_paid_full else (C_AMBER_BG if is_partial else C_ROSE_BG)),
    ]
    day_tbl.setStyle(TableStyle(t_style))
    story.append(day_tbl)
    story.append(Spacer(1, 8 * mm))

    sig_flow = _rl_image(sig_bytes, 36 * mm, 12 * mm) or Spacer(36 * mm, 12 * mm)
    sig_tbl = Table([[sig_flow], [_p("Authorised Signature", st["right"])]], colWidths=[avail_w])
    sig_tbl.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(sig_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_attendance_statement_pdf(
    slip: dict,
    branch_phone: Optional[str] = None,
    org: Optional[dict] = None,
) -> bytes:
    """Render Staff Duty & Attendance Statement PDF."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    emp = slip["employee"]
    period = slip["period"]
    s = slip["summary"]
    days_rows = slip.get("days") or []
    helpdesk = (branch_phone or org.get("phone") or "").strip()
    sub = "Staff Duty & Attendance Statement Report" + (f"  |  Helpdesk: {helpdesk}" if helpdesk else "")
    range_lbl = (
        f"{format_slash_date(period.get('start'))} to {format_slash_date(period.get('end'))}"
        if period.get("start") and period.get("end")
        else month_label(period.get("month") or "")
    )

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Attendance Statement - {emp.get('name', 'Staff')}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=sub,
            right_title=range_lbl,
            banner_color=C_PRIMARY,
            footer_text=f"{org['org_name']}" + (f" (Helpline: {helpdesk})" if helpdesk else "") + "   |   Confidential",
        )

    story: List[Any] = []
    rate_str = format_inr(emp.get("daily_rate")) + "/day" if emp.get("daily_rate") else "—"
    meta_tbl = Table(
        [
            [
                _pr(f"<font size='12'><b>{escape(emp.get('name', ''))}</b></font><br/><font size='8' color='#64748b'>Staff ID: {escape(str(emp.get('code') or ''))}  &middot;  Designation: {escape(str(emp.get('category') or 'Staff'))}  &middot;  Daily Rate: {escape(rate_str)}</font>", st["normal"]),
                _pr(f"<font size='8' color='#64748b'>Statement Generated: {escape(format_slash_date(now_ist().date()))}</font>", st["right"]),
            ]
        ],
        colWidths=[avail_w * 0.7, avail_w * 0.3],
    )
    meta_tbl.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(meta_tbl)
    story.append(Spacer(1, 3 * mm))

    sum_tbl = Table(
        [
            [_p(h, st["th_c"]) for h in ("Payable Days", "Total Shifts", "Present", "Half Days", "Off / Leave", "Gross Pay")],
            [
                _p(str(s.get("payable_days", s.get("worked_days", 0))), ParagraphStyle("pd", parent=st["center_bold"], textColor=C_PRIMARY)),
                _p(str(s.get("total_shifts", s.get("present_days", 0))), st["center"]),
                _p(str(s.get("present_days", 0)), st["center"]),
                _p(str(s.get("half_days", 0)), st["center"]),
                _p(str((s.get("off_days") or 0) + (s.get("leave_days") or 0)), st["center"]),
                _p(format_inr(s.get("gross_pay", 0)), st["right_bold"]),
            ],
        ],
        colWidths=[avail_w / 6.0] * 6,
    )
    sum_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, C_BORDER),
                ("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(sum_tbl)
    story.append(Spacer(1, 3 * mm))

    abs_dates = slip.get("absent_dates") or s.get("absent_dates") or []
    if abs_dates:
        story.append(_p(f"Absent on: {', '.join(str(x) for x in abs_dates)}", st["rose_bold"]))
        story.append(Spacer(1, 2.5 * mm))

    status_lbls = {"present": "Present", "half_day": "Half day", "absent": "Absent", "leave": "Off", "off": "Off", "unmarked": "—"}
    cols = [avail_w * 0.12, avail_w * 0.06, avail_w * 0.20, avail_w * 0.09, avail_w * 0.14, avail_w * 0.18, avail_w * 0.10, avail_w * 0.11]
    rows: List[List[Any]] = [
        [_p(h, st["th"]) for h in ("Date", "Day", "Duty Window", "Duration", "Shift", "Customer / Patient", "Status")] + [_p("Amount", st["th_r"])]
    ]
    for d in days_rows:
        d_str = str(d.get("date") or "")
        st_val = str(d.get("status") or "unmarked")
        inactive = st_val in ("off", "leave", "absent", "unmarked")
        timing = "-" if inactive else (f"{format_time_12h(d.get('start_time')) or '?'} - {format_time_12h(d.get('end_time')) or '?'}" if (d.get("start_time") or d.get("end_time")) else _shift_display_for_day(d))
        dur = "-" if inactive else (d.get("duration") or ("12 hrs" if st_val == "half_day" else ("24 hrs" if d.get("shift") == "full_24h" else "12 hrs")))
        cst = st["rose_bold"] if st_val == "absent" else (st["amber_bold"] if st_val == "half_day" else st["small"])
        rows.append(
            [
                _p(d_str, cst),
                _p(weekday_short(d_str), cst),
                _p(timing, cst),
                _p(dur, cst),
                _p(_shift_title(d.get("shift")), cst),
                _p(str(d.get("customer_name") or "—"), cst),
                _p(status_lbls.get(st_val, st_val), cst),
                _p(format_inr(d.get("amount")) if d.get("amount") else "—", ParagraphStyle("am", parent=cst, alignment=TA_RIGHT)),
            ]
        )

    t = Table(rows, colWidths=cols, repeatRows=1)
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]),
                ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(t)
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 3. Client Receipt, Staff Salary Voucher & Staff Payment Statement PDFs
# ---------------------------------------------------------------------------


async def render_client_receipt_pdf(data: dict, org: Optional[dict] = None) -> bytes:
    """Render A5 Landscape Official Client Payment Receipt PDF (RCP-XXX)."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A5)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=12 * mm,
        title=f"Receipt {data.get('receipt_no') or ''}",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    branch_bits = [
        (data.get("branch_city") or data.get("location_name") or "").upper(),
        data.get("branch_pincode") or "",
    ]
    loc_txt = " ".join(p for p in branch_bits if p)
    mob = (data.get("branch_phone") or org.get("phone") or "").strip()
    sub = "  |  ".join(p for p in (loc_txt, f"Mob: {mob}" if mob else "") if p) or org.get("tagline", "")

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=sub,
            right_title="PAYMENT RECEIPT",
            right_sub=str(data.get("receipt_no") or "RCP-DRAFT"),
            banner_color=C_PRIMARY,
            footer_text=f"{org['org_name']}   |   Official Payment Receipt",
        )

    story: List[Any] = []
    bill_lbl = data.get("bill_no_formatted") or (format_bill_no(data.get("bill_no")) if data.get("bill_no") else "On Account")
    mode_lbl = str(data.get("mode") or "cash").replace("_", " ").upper()
    if data.get("transaction_id"):
        mode_lbl += f" (Ref: {data['transaction_id']})"

    left_html = (
        "<font size='7.5' color='#64748b'><b>RECEIVED WITH THANKS FROM</b></font><br/>"
        f"<font size='11'><b>{escape(str(data.get('customer_name') or ''))}</b></font>"
    )
    if data.get("phone"):
        left_html += f"<br/><font size='8.5' color='#64748b'>Phone: {escape(str(data['phone']))}</font>"
    if data.get("location_name"):
        left_html += f"<br/><font size='8.5' color='#64748b'>Branch: {escape(str(data['location_name']))}</font>"

    right_html = (
        "<font size='7.5' color='#64748b'><b>RECEIPT DETAILS</b></font><br/>"
        f"<font size='9'><b>Date: {escape(format_slash_date(data.get('date') or now_ist().date()))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Bill / Invoice: {escape(str(bill_lbl))}</font><br/>"
        f"<font size='8.5' color='#64748b'>Mode: {escape(mode_lbl)}</font>"
    )

    info_tbl = Table([[_pr(left_html, st["normal"]), _pr(right_html, st["right"])]], colWidths=[avail_w * 0.52, avail_w * 0.48])
    info_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(info_tbl)
    story.append(Spacer(1, 5 * mm))

    amt_left = f"<font size='8' color='#0f766e'><b>AMOUNT RECEIVED</b></font><br/><font size='16' color='#0f766e'><b>{escape(format_inr(data.get('amount', 0)))}</b></font>"
    amt_right = ""
    if data.get("outstanding_amount") is not None:
        amt_right = (
            f"<font size='8'>Total Billed: <b>{escape(format_inr(data.get('invoiced_amount', 0)))}</b>  |  "
            f"Paid to Date: <b>{escape(format_inr(data.get('total_received', data.get('amount', 0))))}</b>  |  "
            f"Balance Due: <b>{escape(format_inr(data.get('outstanding_amount', 0)))}</b></font>"
        )

    box_tbl = Table([[_pr(amt_left, st["normal"]), _pr(amt_right, st["right"])]], colWidths=[avail_w * 0.38, avail_w * 0.62])
    box_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), C_MINT_BG),
                ("BOX", (0, 0), (-1, -1), 1.0, C_PRIMARY),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(box_tbl)

    if data.get("note"):
        story.append(Spacer(1, 3 * mm))
        story.append(_pr(f"<font size='8' color='#64748b'><i>Note: {escape(str(data['note']))}</i></font>", st["normal"]))

    story.append(Spacer(1, 8 * mm))
    gen_str = f"Generated {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST"
    if data.get("received_by"):
        gen_str += f"  |  Collected by: {data['received_by']}"
    sig_flow = _rl_image(sig_bytes, 30 * mm, 9 * mm) or Spacer(30 * mm, 9 * mm)
    right_sig = Table([[sig_flow], [_p("Authorized Signatory", st["right"])]], colWidths=[avail_w * 0.38])
    right_sig.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    foot_tbl = Table([[_p(gen_str, st["muted"]), right_sig]], colWidths=[avail_w * 0.62, avail_w * 0.38])
    foot_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(foot_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_expense_voucher_pdf(data: dict, org: Optional[dict] = None) -> bytes:
    """Render A5 Landscape Official Operating / Travel / Staff Expense Voucher PDF (EXP-XXX)."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A5)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=12 * mm,
        title=f"Expense Voucher {data.get('voucher_no') or ''}",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Operating & Miscellaneous Expense Payment Voucher",
            right_title="EXPENSE VOUCHER",
            right_sub=str(data.get("voucher_no") or "EXP-DRAFT"),
            banner_color=C_AMBER,
            footer_text=f"{org['org_name']}   |   Official Expense Voucher",
        )

    story: List[Any] = []
    mode_lbl = str(data.get("mode") or "cash").replace("_", " ").upper()
    if data.get("transaction_id"):
        mode_lbl += f" (Ref: {data['transaction_id']})"
    cat_title = str(data.get("category") or "Expense").replace("_", " ").title()
    branch_line = "  |  ".join(
        p
        for p in (
            data.get("location_name"),
            data.get("branch_city"),
            f"Mob: {data['branch_phone']}" if data.get("branch_phone") else None,
        )
        if p
    )

    left_html = (
        "<font size='7.5' color='#64748b'><b>EXPENSE HEAD / CATEGORY</b></font><br/>"
        f"<font size='12'><b>{escape(cat_title)}</b></font>"
    )
    if data.get("employee_name"):
        left_html += f"<br/><font size='8.5' color='#475569'>Staff Linked: <b>{escape(str(data['employee_name']))}</b></font>"
    if branch_line:
        left_html += f"<br/><font size='8' color='#64748b'>{escape(branch_line)}</font>"

    right_html = (
        "<font size='7.5' color='#64748b'><b>VOUCHER DETAILS</b></font><br/>"
        f"<font size='9'><b>Date: {escape(format_slash_date(data.get('date') or now_ist().date()))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Voucher: <b>{escape(str(data.get('voucher_no') or 'EXP'))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Mode: {escape(mode_lbl)}</font>"
    )

    info_tbl = Table([[_pr(left_html, st["normal"]), _pr(right_html, st["right"])]], colWidths=[avail_w * 0.55, avail_w * 0.45])
    info_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(info_tbl)
    story.append(Spacer(1, 5 * mm))

    amt_left = (
        "<font size='8' color='#b45309'><b>EXPENSE AMOUNT PAID</b></font><br/>"
        f"<font size='16' color='#b45309'><b>{escape(format_inr(data.get('amount', 0)))}</b></font>"
    )
    amt_right = (
        f"<font size='8.5'>Category: <b>{escape(cat_title)}</b>"
        + (f"  |  Paid By: <b>{escape(str(data['paid_by']))}</b>" if data.get("paid_by") else "")
        + "</font>"
    )

    box_tbl = Table([[_pr(amt_left, st["normal"]), _pr(amt_right, st["right"])]], colWidths=[avail_w * 0.42, avail_w * 0.58])
    box_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), C_AMBER_BG),
                ("BOX", (0, 0), (-1, -1), 1.0, C_AMBER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(box_tbl)

    if data.get("note"):
        story.append(Spacer(1, 3.5 * mm))
        story.append(_pr(f"<font size='8.5' color='#475569'><i>Details / Note: {escape(str(data['note']))}</i></font>", st["normal"]))

    story.append(Spacer(1, 8 * mm))
    gen_str = f"Generated {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST"
    if data.get("paid_by"):
        gen_str += f"  |  Authorized by: {data['paid_by']}"
    sig_flow = _rl_image(sig_bytes, 30 * mm, 9 * mm) or Spacer(30 * mm, 9 * mm)
    right_sig = Table([[sig_flow], [_p("Authorized Signature", st["right"])]], colWidths=[avail_w * 0.38])
    right_sig.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    foot_tbl2 = Table([[_p(gen_str, st["muted"]), right_sig]], colWidths=[avail_w * 0.62, avail_w * 0.38])
    foot_tbl2.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(foot_tbl2)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_expense_statement_pdf(
    *,
    ledger: dict,
    start: str,
    end: str,
    branch_name: str,
    org: Optional[dict] = None,
) -> bytes:
    """Render Date-wise & Category-wise Operating + Duty Expense Statement PDF."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Expense Statement {start} to {end}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Date-wise Operating, Office, Fuel, Travel & Staff Expense Statement",
            right_title="EXPENSE STATEMENT",
            right_sub=f"{start} to {end}",
            banner_color=C_AMBER,
        )

    s = ledger.get("summary") or {}
    story: List[Any] = [
        _p(
            f"Period: {start} to {end}   |   Branch: {branch_name}   |   "
            f"Vouchers: {s.get('count', 0)}   |   Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST",
            st["muted"],
        ),
        Spacer(1, 3 * mm),
    ]

    duty_all = int(s.get("duty_expense_total", 0) or 0) + int(s.get("ongoing_duty_expense_total", 0) or 0)
    kpi_rows = [
        [_p("Operating Expenses", st["th_c"]), _p("Assignment Duty Exp.", st["th_c"]), _p("Combined Total Expenses", st["th_c"])],
        [
            _p(format_inr(s.get("operating_total", 0)), st["center_bold"]),
            _p(format_inr(duty_all), st["center_bold"]),
            _p(format_inr(s.get("combined_total", 0)), st["center_bold"]),
        ],
    ]
    kt = Table(kpi_rows, colWidths=[avail_w / 3.0] * 3)
    kt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_AMBER), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.extend([kt, Spacer(1, 4 * mm)])

    by_cat = s.get("by_category") or {}
    if by_cat:
        crows = [[_p("Expense Category", st["th"]), _p("Total Amount", st["th_r"])]] + [
            [_p(str(k).replace("_", " ").title(), st["normal"]), _p(format_inr(v), st["right_bold"])]
            for k, v in by_cat.items()
        ]
        ct = Table(crows, colWidths=[avail_w * 0.65, avail_w * 0.35])
        ct.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_SLATE), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([ct, Spacer(1, 4 * mm)])

    items = ledger.get("items") or []
    erows: List[List[Any]] = [
        [_p(h, st["th"]) for h in ("Date", "Voucher", "Category", "Staff / Branch", "Mode / Note")] + [_p("Amount", st["th_r"])]
    ]
    for it in items:
        staff_b = " · ".join(x for x in (it.get("employee_name"), it.get("location_name")) if x)
        mode_n = str(it.get("mode") or "cash").replace("_", " ").upper()
        if it.get("note"):
            mode_n += f"\n{it['note']}"
        erows.append([
            _p(format_slash_date(it.get("date")), st["small"]),
            _p(str(it.get("voucher_no") or "EXP"), st["bold_sm"]),
            _p(str(it.get("category") or "").replace("_", " ").title(), st["small"]),
            _p(staff_b or "—", st["small"]),
            _p(mode_n, st["small"]),
            _p(format_inr(it.get("amount", 0)), st["right_bold"]),
        ])
    if not items:
        erows.append([_p("No operating expenses recorded in this period.", st["muted"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"])])

    et = Table(
        erows,
        colWidths=[avail_w * 0.13, avail_w * 0.12, avail_w * 0.18, avail_w * 0.20, avail_w * 0.23, avail_w * 0.14],
        repeatRows=1,
    )
    et.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    story.append(et)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_staff_voucher_pdf(data: dict, org: Optional[dict] = None) -> bytes:
    """Render A5 Landscape Official Staff Salary Payout Voucher PDF (PAY-XXX)."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A5)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=12 * mm,
        title=f"Voucher {data.get('voucher_no') or ''}",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Staff Payroll & Disbursement Voucher",
            right_title="SALARY VOUCHER",
            right_sub=str(data.get("voucher_no") or "PAY-DRAFT"),
            banner_color=C_INDIGO,
            footer_text=f"{org['org_name']}   |   Official Salary Voucher",
        )

    story: List[Any] = []
    sub_info = " · ".join(p for p in (data.get("code"), data.get("category")) if p)
    mode_lbl = str(data.get("mode") or "cash").replace("_", " ").upper()
    if data.get("transaction_id"):
        mode_lbl += f" (Ref: {data['transaction_id']})"
    m_lbl = month_label(data["month"]) if data.get("month") else "—"

    left_html = f"<font size='7.5' color='#64748b'><b>PAID TO STAFF MEMBER</b></font><br/><font size='11'><b>{escape(str(data.get('employee_name') or ''))}</b></font>"
    if sub_info:
        left_html += f"<br/><font size='8.5' color='#64748b'>{escape(sub_info)}</font>"

    right_html = (
        "<font size='7.5' color='#64748b'><b>VOUCHER DETAILS</b></font><br/>"
        f"<font size='9'><b>Date: {escape(format_slash_date(data.get('date') or now_ist().date()))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Salary Month: {escape(m_lbl)}</font><br/>"
        f"<font size='8.5' color='#64748b'>Mode: {escape(mode_lbl)}</font>"
    )

    info_tbl = Table([[_pr(left_html, st["normal"]), _pr(right_html, st["right"])]], colWidths=[avail_w * 0.52, avail_w * 0.48])
    info_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(info_tbl)
    story.append(Spacer(1, 5 * mm))

    amt_left = f"<font size='8' color='#4338ca'><b>AMOUNT PAID</b></font><br/><font size='16' color='#4338ca'><b>{escape(format_inr(data.get('amount', 0)))}</b></font>"
    amt_right = ""
    if data.get("remaining_amount") is not None:
        amt_right = (
            f"<font size='8'>Salary Due: <b>{escape(format_inr(data.get('salary_due', 0)))}</b>  |  "
            f"Paid Total: <b>{escape(format_inr(data.get('total_paid', data.get('amount', 0))))}</b>  |  "
            f"Balance Due: <b>{escape(format_inr(data.get('remaining_amount', 0)))}</b></font>"
        )

    box_tbl = Table([[_pr(amt_left, st["normal"]), _pr(amt_right, st["right"])]], colWidths=[avail_w * 0.38, avail_w * 0.62])
    box_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), C_INDIGO_BG),
                ("BOX", (0, 0), (-1, -1), 1.0, C_INDIGO),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(box_tbl)

    if data.get("note"):
        story.append(Spacer(1, 3 * mm))
        story.append(_pr(f"<font size='8' color='#64748b'><i>Note: {escape(str(data['note']))}</i></font>", st["normal"]))

    story.append(Spacer(1, 8 * mm))
    gen_str = f"Generated {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST"
    if data.get("paid_by"):
        gen_str += f"  |  Authorized by: {data['paid_by']}"
    sig_flow = _rl_image(sig_bytes, 30 * mm, 9 * mm) or Spacer(30 * mm, 9 * mm)
    right_sig = Table([[sig_flow], [_p("Staff / Authorized Signature", st["right"])]], colWidths=[avail_w * 0.38])
    right_sig.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    foot_tbl = Table([[_p(gen_str, st["muted"]), right_sig]], colWidths=[avail_w * 0.62, avail_w * 0.38])
    foot_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(foot_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_expense_voucher_pdf(data: dict, org: Optional[dict] = None) -> bytes:
    """Render A5 Landscape Official Operating / Travel / Staff Expense Voucher PDF (EXP-XXX)."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A5)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=12 * mm,
        title=f"Expense Voucher {data.get('voucher_no') or ''}",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Operating & Miscellaneous Expense Payment Voucher",
            right_title="EXPENSE VOUCHER",
            right_sub=str(data.get("voucher_no") or "EXP-DRAFT"),
            banner_color=C_AMBER,
            footer_text=f"{org['org_name']}   |   Official Expense Voucher",
        )

    story: List[Any] = []
    mode_lbl = str(data.get("mode") or "cash").replace("_", " ").upper()
    if data.get("transaction_id"):
        mode_lbl += f" (Ref: {data['transaction_id']})"
    cat_title = str(data.get("category") or "Expense").replace("_", " ").title()
    branch_line = "  |  ".join(
        p
        for p in (
            data.get("location_name"),
            data.get("branch_city"),
            f"Mob: {data['branch_phone']}" if data.get("branch_phone") else None,
        )
        if p
    )

    left_html = (
        "<font size='7.5' color='#64748b'><b>EXPENSE HEAD / CATEGORY</b></font><br/>"
        f"<font size='12'><b>{escape(cat_title)}</b></font>"
    )
    if data.get("employee_name"):
        left_html += f"<br/><font size='8.5' color='#475569'>Staff Linked: <b>{escape(str(data['employee_name']))}</b></font>"
    if branch_line:
        left_html += f"<br/><font size='8' color='#64748b'>{escape(branch_line)}</font>"

    right_html = (
        "<font size='7.5' color='#64748b'><b>VOUCHER DETAILS</b></font><br/>"
        f"<font size='9'><b>Date: {escape(format_slash_date(data.get('date') or now_ist().date()))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Voucher: <b>{escape(str(data.get('voucher_no') or 'EXP'))}</b></font><br/>"
        f"<font size='8.5' color='#64748b'>Mode: {escape(mode_lbl)}</font>"
    )

    info_tbl = Table([[_pr(left_html, st["normal"]), _pr(right_html, st["right"])]], colWidths=[avail_w * 0.55, avail_w * 0.45])
    info_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(info_tbl)
    story.append(Spacer(1, 5 * mm))

    amt_left = (
        "<font size='8' color='#b45309'><b>EXPENSE AMOUNT PAID</b></font><br/>"
        f"<font size='16' color='#b45309'><b>{escape(format_inr(data.get('amount', 0)))}</b></font>"
    )
    amt_right = (
        f"<font size='8.5'>Category: <b>{escape(cat_title)}</b>"
        + (f"  |  Paid By: <b>{escape(str(data['paid_by']))}</b>" if data.get("paid_by") else "")
        + "</font>"
    )

    box_tbl = Table([[_pr(amt_left, st["normal"]), _pr(amt_right, st["right"])]], colWidths=[avail_w * 0.42, avail_w * 0.58])
    box_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), C_AMBER_BG),
                ("BOX", (0, 0), (-1, -1), 1.0, C_AMBER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(box_tbl)

    if data.get("note"):
        story.append(Spacer(1, 3.5 * mm))
        story.append(_pr(f"<font size='8.5' color='#475569'><i>Details / Note: {escape(str(data['note']))}</i></font>", st["normal"]))

    story.append(Spacer(1, 8 * mm))
    gen_str = f"Generated {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST"
    if data.get("paid_by"):
        gen_str += f"  |  Authorized by: {data['paid_by']}"
    sig_flow = _rl_image(sig_bytes, 30 * mm, 9 * mm) or Spacer(30 * mm, 9 * mm)
    right_sig = Table([[sig_flow], [_p("Authorized Signature", st["right"])]], colWidths=[avail_w * 0.38])
    right_sig.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    foot_tbl2 = Table([[_p(gen_str, st["muted"]), right_sig]], colWidths=[avail_w * 0.62, avail_w * 0.38])
    foot_tbl2.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(foot_tbl2)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_expense_statement_pdf(
    *,
    ledger: dict,
    start: str,
    end: str,
    branch_name: str,
    org: Optional[dict] = None,
) -> bytes:
    """Render Date-wise & Category-wise Operating + Duty Expense Statement PDF."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Expense Statement {start} to {end}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Date-wise Operating, Office, Fuel, Travel & Staff Expense Statement",
            right_title="EXPENSE STATEMENT",
            right_sub=f"{start} to {end}",
            banner_color=C_AMBER,
        )

    s = ledger.get("summary") or {}
    story: List[Any] = [
        _p(
            f"Period: {start} to {end}   |   Branch: {branch_name}   |   "
            f"Vouchers: {s.get('count', 0)}   |   Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST",
            st["muted"],
        ),
        Spacer(1, 3 * mm),
    ]

    duty_all = int(s.get("duty_expense_total", 0) or 0) + int(s.get("ongoing_duty_expense_total", 0) or 0)
    kpi_rows = [
        [_p("Operating Expenses", st["th_c"]), _p("Assignment Duty Exp.", st["th_c"]), _p("Combined Total Expenses", st["th_c"])],
        [
            _p(format_inr(s.get("operating_total", 0)), st["center_bold"]),
            _p(format_inr(duty_all), st["center_bold"]),
            _p(format_inr(s.get("combined_total", 0)), st["center_bold"]),
        ],
    ]
    kt = Table(kpi_rows, colWidths=[avail_w / 3.0] * 3)
    kt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_AMBER), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.extend([kt, Spacer(1, 4 * mm)])

    by_cat = s.get("by_category") or {}
    if by_cat:
        crows = [[_p("Expense Category", st["th"]), _p("Total Amount", st["th_r"])]] + [
            [_p(str(k).replace("_", " ").title(), st["normal"]), _p(format_inr(v), st["right_bold"])]
            for k, v in by_cat.items()
        ]
        ct = Table(crows, colWidths=[avail_w * 0.65, avail_w * 0.35])
        ct.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_SLATE), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([ct, Spacer(1, 4 * mm)])

    items = ledger.get("items") or []
    erows: List[List[Any]] = [
        [_p(h, st["th"]) for h in ("Date", "Voucher", "Category", "Staff / Branch", "Mode / Note")] + [_p("Amount", st["th_r"])]
    ]
    for it in items:
        staff_b = " · ".join(x for x in (it.get("employee_name"), it.get("location_name")) if x)
        mode_n = str(it.get("mode") or "cash").replace("_", " ").upper()
        if it.get("note"):
            mode_n += f"\n{it['note']}"
        erows.append([
            _p(format_slash_date(it.get("date")), st["small"]),
            _p(str(it.get("voucher_no") or "EXP"), st["bold_sm"]),
            _p(str(it.get("category") or "").replace("_", " ").title(), st["small"]),
            _p(staff_b or "—", st["small"]),
            _p(mode_n, st["small"]),
            _p(format_inr(it.get("amount", 0)), st["right_bold"]),
        ])
    if not items:
        erows.append([_p("No operating expenses recorded in this period.", st["muted"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"]), _p("", st["small"])])

    et = Table(
        erows,
        colWidths=[avail_w * 0.13, avail_w * 0.12, avail_w * 0.18, avail_w * 0.20, avail_w * 0.23, avail_w * 0.14],
        repeatRows=1,
    )
    et.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    story.append(et)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_staff_payment_statement_pdf(
    stmt: dict,
    branch_info: Optional[dict] = None,
    org: Optional[dict] = None,
) -> bytes:
    """Render A4 Portrait Staff Payment Statement PDF."""
    if org is None:
        org = await get_org_context()
    sig_bytes = await _fetch_image_bytes(org.get("signature_url"))
    st = _styles()

    emp = stmt["employee"]
    period = stmt["period"]
    s = stmt["summary"]
    payments = stmt.get("payments") or []
    daily_entries = stmt.get("daily_entries") or []

    b_city = (branch_info or {}).get("city") or emp.get("location_name") or ""
    b_pin = (branch_info or {}).get("pincode") or ""
    b_phone = (branch_info or {}).get("phone") or org.get("phone") or ""
    sub = "  |  ".join(p for p in (" ".join(x for x in (b_city.upper(), b_pin) if x), f"Mob: {b_phone}" if b_phone else "") if p) or org.get("tagline", "")
    range_str = f"{format_slash_date(period.get('start'))} to {format_slash_date(period.get('end'))}"

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Staff Payment Statement - {emp.get('name', 'Staff')}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=sub,
            right_title="STAFF PAYMENT STATEMENT",
            right_sub=range_str,
            banner_color=C_INDIGO,
            footer_text=f"{org['org_name']}   |   Staff Payment Statement",
        )

    story: List[Any] = []
    sub_parts = [emp.get("code"), emp.get("category"), f"Mob: {emp['phone']}" if emp.get("phone") else None, emp.get("location_name")]
    sub_line = "  ·  ".join(str(p) for p in sub_parts if p)
    rate_str = f"{format_inr(emp.get('daily_rate'))}/day" if emp.get("daily_rate") else "—"
    meta_tbl = Table(
        [
            [
                _pr(f"<font size='12'><b>{escape(str(emp.get('name') or ''))}</b></font><br/><font size='8' color='#64748b'>{escape(sub_line)}</font>", st["normal"]),
                _pr(f"<font size='8' color='#64748b'>Generated: {escape(now_ist().strftime('%d/%m/%Y %I:%M %p'))} IST<br/>Daily Rate: {escape(rate_str)}</font>", st["right"]),
            ]
        ],
        colWidths=[avail_w * 0.62, avail_w * 0.38],
    )
    meta_tbl.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(meta_tbl)
    story.append(Spacer(1, 3 * mm))

    st_map = {"paid": "PAID", "partial": "PARTIAL", "advance": "ADVANCE", "no_due": "NO DUES"}
    status_text = st_map.get(str(s.get("status") or ""), "PENDING")
    adv_amt = int(s.get("advance_amount") or 0)
    rem_amt = int(s.get("remaining_amount") or 0)
    sal_due = int(s.get("salary_due") or 0)
    paid_amt = int(s.get("paid_amount") or 0)

    sum_tbl = Table(
        [
            [_p(h, st["th_c"]) for h in ("Payable Days", "Total Salary", "Total Paid", "Advance Paid" if adv_amt > 0 else "Balance Remaining", "Status")],
            [
                _p(f"{s.get('payable_days', 0)} Days", st["center"]),
                _p(format_inr(sal_due), st["center_bold"]),
                _p(format_inr(paid_amt), ParagraphStyle("tp", parent=st["center_bold"], textColor=C_PRIMARY)),
                _p(format_inr(adv_amt if adv_amt > 0 else rem_amt), ParagraphStyle("br", parent=st["center_bold"], textColor=C_ROSE if rem_amt > 0 else C_PRIMARY)),
                _p(status_text, st["center_bold"]),
            ],
        ],
        colWidths=[avail_w / 5.0] * 5,
    )
    sum_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, C_BORDER),
                ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(sum_tbl)
    story.append(Spacer(1, 3 * mm))

    cust_totals: Dict[str, Dict[str, float]] = {}
    for d in daily_entries:
        if d.get("status") not in ("present", "half_day"):
            continue
        k = d.get("customer_name") or "Duty"
        cur = cust_totals.setdefault(k, {"days": 0.0, "amount": 0})
        cur["days"] += 0.5 if d.get("status") == "half_day" else 1.0
        cur["amount"] += int(d.get("amount") or 0)
    if cust_totals:
        duty_summary = ", ".join(f"{k} ({v['days']:g}d = {format_inr(v['amount'])})" for k, v in cust_totals.items())
        story.append(_p(f"Duty Summary: {duty_summary}", st["muted"]))
        story.append(Spacer(1, 3 * mm))

    story.append(_p(f"PAYMENT HISTORY ({len(payments)})", st["bold"]))
    story.append(Spacer(1, 1.5 * mm))

    p_cols = [avail_w * 0.14, avail_w * 0.15, avail_w * 0.25, avail_w * 0.30, avail_w * 0.16]
    p_rows: List[List[Any]] = [
        [_p("Date", st["th"]), _p("Voucher No", st["th"]), _p("Payment Mode & Ref", st["th"]), _p("Paid By & Note", st["th"]), _p("Amount Paid", st["th_r"])]
    ]
    if payments:
        for p in payments:
            m_lbl = str(p.get("mode") or "cash").replace("_", " ").upper()
            if p.get("transaction_id"):
                m_lbl += f" · {p['transaction_id']}"
            notes = " — ".join(str(x) for x in (p.get("paid_by"), p.get("note")) if x) or "—"
            p_rows.append(
                [
                    _p(format_slash_date(p.get("date") or ""), st["small"]),
                    _p(str(p.get("voucher_no") or ""), ParagraphStyle("vn", parent=st["bold_sm"], textColor=C_INDIGO)),
                    _p(m_lbl, st["small"]),
                    _p(notes, st["small"]),
                    _p(format_inr(p.get("amount", 0)), ParagraphStyle("pa", parent=st["right_bold"], fontSize=8, textColor=C_INDIGO)),
                ]
            )
    else:
        p_rows.append([_p("—", st["small"]), _p("—", st["small"]), _p("No payments recorded in this date range.", st["muted"]), _p("—", st["small"]), _p(format_inr(0), st["right"])])

    fs = len(p_rows)
    p_rows.append([_p(f"Total Salary ({s.get('payable_days', 0)} Days)", st["right_bold"]), "", "", "", _p(format_inr(sal_due), st["right_bold"])])
    p_rows.append([_p("Total Paid", ParagraphStyle("tp2", parent=st["right_bold"], textColor=C_PRIMARY)), "", "", "", _p(format_inr(paid_amt), ParagraphStyle("tp2v", parent=st["right_bold"], textColor=C_PRIMARY))])
    rem_txt = "Advance Paid" if adv_amt > 0 else "Balance Remaining"
    rem_val_str = format_inr(adv_amt) if adv_amt > 0 else (f"{format_inr(0)} (Settled)" if rem_amt == 0 and sal_due > 0 else format_inr(rem_amt))
    rem_c = C_ROSE if rem_amt > 0 else C_PRIMARY
    p_rows.append([_p(rem_txt, ParagraphStyle("rl", parent=st["right_bold"], textColor=rem_c)), "", "", "", _p(rem_val_str, ParagraphStyle("rv", parent=st["right_bold"], textColor=rem_c))])

    p_tbl = Table(p_rows, colWidths=p_cols, repeatRows=1)
    p_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_INDIGO),
                ("ROWBACKGROUNDS", (0, 1), (-1, fs - 1), [colors.white, C_LIGHT_BG]),
                ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("SPAN", (0, fs), (3, fs)),
                ("BACKGROUND", (0, fs), (-1, fs), C_ALT_ROW),
                ("SPAN", (0, fs + 1), (3, fs + 1)),
                ("BACKGROUND", (0, fs + 1), (-1, fs + 1), C_MINT_BG),
                ("SPAN", (0, fs + 2), (3, fs + 2)),
                ("BACKGROUND", (0, fs + 2), (-1, fs + 2), C_ROSE_BG if rem_amt > 0 else C_GREEN_BG),
            ]
        )
    )
    story.append(p_tbl)
    story.append(Spacer(1, 8 * mm))

    sig_flow = _rl_image(sig_bytes, 36 * mm, 12 * mm) or Spacer(36 * mm, 12 * mm)
    sig_tbl = Table([[sig_flow], [_p("Authorised Signature", st["right"])]], colWidths=[avail_w])
    sig_tbl.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(sig_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 4. Financial Reports Summary, Detailed Duty Report (PDF + Excel), Deployment PDF
# ---------------------------------------------------------------------------


async def render_reports_summary_pdf(
    *,
    period_label: str,
    start: str,
    end: str,
    branch_name: str,
    pnl: Optional[dict] = None,
    payments: Optional[dict] = None,
    distribution: Optional[dict] = None,
    org: Optional[dict] = None,
) -> bytes:
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=portrait(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=22 * mm,
        bottomMargin=14 * mm,
        title=f"Financial Report - {period_label}",
    )
    avail_w = A4[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=f"{org.get('tagline') or 'Nursing & Home Health Care'} — Financial Report",
            right_title=period_label,
            right_sub=f"{start} to {end}",
            banner_color=C_PRIMARY,
        )

    story: List[Any] = [
        _p(f"Branch: {branch_name}   |   Period: {period_label} ({start} to {end})   |   Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST", st["muted"]),
        Spacer(1, 4 * mm),
    ]

    if pnl:
        rows = [
            [_p("Profit & Loss", st["th"]), _p("Amount", st["th_r"])],
            [_p("Revenue (contracts)", st["normal"]), _p(format_inr(pnl.get("revenue", 0)), st["right_bold"])],
            [_p("Staff Payout", st["normal"]), _p(format_inr(pnl.get("staff_payout", 0)), st["right"])],
            [_p("Other Expense", st["normal"]), _p(format_inr((pnl.get("assignment_expense") or 0) + (pnl.get("general_expense") or 0)), st["right"])],
            [_p("Total Expense", st["normal"]), _p(format_inr(pnl.get("expense", 0)), st["right"])],
            [_p("Profit / Loss", st["bold"]), _p(format_inr(pnl.get("profit", 0)), st["right_bold"])],
            [_p("Margin", st["normal"]), _p(f"{pnl.get('margin_pct', 0)}%", st["right"])],
        ]
        t = Table(rows, colWidths=[avail_w * 0.65, avail_w * 0.35])
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([t, Spacer(1, 4 * mm)])

        exp_by_cat = pnl.get("expense_by_category") or {}
        if exp_by_cat:
            erows = [[_p("Expense Category", st["th"]), _p("Amount", st["th_r"])]] + [
                [_p(str(k), st["normal"]), _p(format_inr(v), st["right"])] for k, v in exp_by_cat.items()
            ]
            et = Table(erows, colWidths=[avail_w * 0.65, avail_w * 0.35])
            et.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_MUTED), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
            story.extend([et, Spacer(1, 4 * mm)])

        payslips = pnl.get("payslips") or []
        if payslips:
            prows = [[_p("Staff Payslip", st["th"]), _p("Engagements", st["th_c"]), _p("Payout", st["th_r"])]] + [
                [_p(str(s.get("employee_name", "")), st["normal"]), _p(str(s.get("engagements", 0)), st["center"]), _p(format_inr(s.get("total_payout", 0)), st["right"])]
                for s in payslips
            ]
            pt = Table(prows, colWidths=[avail_w * 0.55, avail_w * 0.2, avail_w * 0.25])
            pt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_MUTED), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
            story.extend([pt, Spacer(1, 4 * mm)])

    if payments:
        prows = [[_p("Customer Payment", st["th"]), _p("Paid", st["th_r"]), _p("Pending", st["th_r"])]]
        for c in payments.get("customers") or []:
            prows.append([_p(str(c.get("customer_name", "")), st["normal"]), _p(format_inr(c.get("total_paid", 0)), st["right"]), _p(format_inr(c.get("pending", 0)), st["right"])])
        prows.append([_p("TOTAL", st["bold"]), _p(format_inr(payments.get("total_paid", 0)), st["right_bold"]), _p(format_inr(payments.get("total_pending", 0)), st["right_bold"])])
        ct = Table(prows, colWidths=[avail_w * 0.5, avail_w * 0.25, avail_w * 0.25])
        ct.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("BACKGROUND", (0, -1), (-1, -1), C_ALT_ROW), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([ct, Spacer(1, 4 * mm)])

    if distribution:
        drows = [
            [_p("Staff Deployment", st["th"]), _p("Count", st["th_r"])],
            [_p("Total staff", st["normal"]), _p(str(distribution.get("total_staff", 0)), st["right"])],
            [_p("Assigned (distributed)", st["normal"]), _p(str(distribution.get("assigned_staff", 0)), st["right"])],
            [_p("Free (vacancy)", st["normal"]), _p(str(distribution.get("free_staff_count", 0)), st["right"])],
            [_p("Active customers", st["normal"]), _p(str(distribution.get("total_customers", 0)), st["right"])],
        ]
        dt_tbl = Table(drows, colWidths=[avail_w * 0.65, avail_w * 0.35])
        dt_tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.append(dt_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


def _duty_shift_lbl(s: str) -> str:
    return {"full_24h": "24 Hours", "day": "Day Shift", "night": "Night Shift", "morning": "Morning Shift"}.get(s, s)


def _duty_pay_lbl(r: dict) -> str:
    if r.get("payment_type") != "postpaid":
        return "Prepaid (Advance)"
    return "Postpaid (Collected)" if r.get("payment_status") in ("paid", "received") else "Postpaid (Pending)"


async def render_duty_report_pdf(
    *,
    items: Sequence[dict],
    summary: Optional[dict],
    start: str,
    end: str,
    branch_name: str,
    operating_expenses_items: Optional[Sequence[dict]] = None,
    org: Optional[dict] = None,
) -> bytes:
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A4)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=9 * mm,
        rightMargin=9 * mm,
        topMargin=21 * mm,
        bottomMargin=12 * mm,
        title=f"Detailed Duty Report {start} to {end}",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Detailed Duty Engagements, Patient Billing & Staff Payout Ledger",
            right_title=f"{start} to {end}",
            right_sub=f"Branch: {branch_name}",
            banner_color=C_PRIMARY,
        )

    story: List[Any] = [
        _p(f"Report Period: {start} to {end}   |   Branch: {branch_name}   |   Total Duties: {len(items)}   |   Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p')} IST", st["muted"]),
        Spacer(1, 3 * mm),
    ]

    if summary:
        kpi_headers = [
            "Duties", "Client Billed", "Staff Payout", "Duty Exp.", "Office/Other Exp.",
            "Total Exp.", "Net Profit", "Margin %", "Prepaid", "Postpaid Pend.",
        ]
        kpi_vals = [
            str(summary.get("total_duties", 0)),
            format_inr(summary.get("total_billed", 0)),
            format_inr(summary.get("total_staff_payout", 0)),
            format_inr(summary.get("duty_expenses", 0)),
            format_inr(summary.get("operating_expenses", 0)),
            format_inr(summary.get("total_expenses", 0)),
            format_inr(summary.get("total_profit", 0)),
            f"{summary.get('overall_margin_pct', 0)}%",
            format_inr(summary.get("prepaid_total", 0)),
            format_inr(summary.get("postpaid_pending", 0)),
        ]
        kt = Table(
            [[_p(h, st["th_c"]) for h in kpi_headers], [_p(v, st["center_bold"]) for v in kpi_vals]],
            colWidths=[avail_w / 10.0] * 10,
        )
        kt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([kt, Spacer(1, 3 * mm)])

    cols = [avail_w * 0.03, avail_w * 0.12, avail_w * 0.18, avail_w * 0.14, avail_w * 0.09, avail_w * 0.09, avail_w * 0.07, avail_w * 0.09, avail_w * 0.11, avail_w * 0.08]
    rows: List[List[Any]] = [
        [_p(h, st["th"]) for h in ("#", "Dates & Shift", "Patient / Client", "Assigned Staff")] + [_p(h, st["th_r"]) for h in ("Bill", "Pay", "Exp", "Profit")] + [_p("Payment", st["th"]), _p("Status", st["th_c"])]
    ]
    for idx, r in enumerate(items, start=1):
        period_str = f"{r.get('start_date', '')}\n-> {r.get('end_date') or '(ongoing)'}\n{r.get('shift_label') or _duty_shift_lbl(str(r.get('shift') or ''))} ({r.get('duration_days') or 1}d)"
        pat_str = "\n".join(x for x in (r.get("customer_name"), r.get("customer_phone"), r.get("place_name") or r.get("address")) if x)
        nurse_str = "\n".join(x for x in (r.get("employee_name"), r.get("employee_code") or "Staff", r.get("location_name")) if x)
        rows.append(
            [
                _p(str(idx), st["center"]),
                _p(period_str, st["small"]),
                _p(pat_str, st["small"]),
                _p(nurse_str, st["small"]),
                _p(format_inr(r.get("customer_rate", 0)), ParagraphStyle("r1", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(format_inr(r.get("employee_payout", 0)), ParagraphStyle("r2", parent=st["small"], alignment=TA_RIGHT)),
                _p(format_inr(r.get("other_expense", 0)), ParagraphStyle("r3", parent=st["small"], alignment=TA_RIGHT)),
                _p(f"{format_inr(r.get('profit', 0))}\n({r.get('margin_pct', 0)}%)", ParagraphStyle("r4", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(_duty_pay_lbl(r), st["small"]),
                _p(str(r.get("status") or "").upper(), st["center"]),
            ]
        )

    if summary:
        rows.append(
            [
                _p("TOTAL", st["bold_sm"]),
                _p(f"{len(items)} Duties", st["bold_sm"]),
                _p("—", st["small"]),
                _p("—", st["small"]),
                _p(format_inr(summary.get("total_billed", 0)), ParagraphStyle("t1", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(format_inr(summary.get("total_staff_payout", 0)), ParagraphStyle("t2", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(f"Duty: {format_inr(summary.get('duty_expenses', 0))}\nOffice: {format_inr(summary.get('operating_expenses', 0))}\nAll: {format_inr(summary.get('total_expenses', 0))}", ParagraphStyle("t3", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(f"{format_inr(summary.get('total_profit', 0))}\n({summary.get('overall_margin_pct', 0)}%)", ParagraphStyle("t4", parent=st["bold_sm"], alignment=TA_RIGHT)),
                _p(f"Prepaid: {format_inr(summary.get('prepaid_total', 0))}\nPending: {format_inr(summary.get('postpaid_pending', 0))}", st["small"]),
                _p("—", st["center"]),
            ]
        )

    t = Table(rows, colWidths=cols, repeatRows=1)
    t_style = [
        ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]),
        ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    if summary:
        t_style.append(("BACKGROUND", (0, -1), (-1, -1), C_ALT_ROW))
    t.setStyle(TableStyle(t_style))
    story.append(t)

    op_items = list(operating_expenses_items or [])
    if op_items:
        story.append(Spacer(1, 4 * mm))
        story.append(_p("Operating, Office, Travel & Staff Expenses in Period", st["bold"]))
        story.append(Spacer(1, 1.5 * mm))
        op_rows = [[_p(h, st["th"]) for h in ("Date", "Voucher", "Category", "Staff / Branch", "Note")] + [_p("Amount", st["th_r"])]]
        for ex in op_items:
            sb = " · ".join(x for x in (ex.get("employee_name"), ex.get("location_name")) if x)
            op_rows.append([
                _p(format_slash_date(ex.get("date")), st["small"]),
                _p(str(ex.get("voucher_no") or "EXP"), st["bold_sm"]),
                _p(str(ex.get("category") or "").replace("_", " ").title(), st["small"]),
                _p(sb or "—", st["small"]),
                _p(str(ex.get("note") or "—"), st["small"]),
                _p(format_inr(ex.get("amount", 0)), st["right_bold"]),
            ])
        op_t = Table(op_rows, colWidths=[avail_w * 0.12, avail_w * 0.12, avail_w * 0.18, avail_w * 0.22, avail_w * 0.24, avail_w * 0.12], repeatRows=1)
        op_t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_AMBER), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        story.append(op_t)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


async def render_duty_report_excel(
    *,
    items: Sequence[dict],
    summary: Optional[dict],
    start: str,
    end: str,
    branch_name: str,
    operating_expenses_items: Optional[Sequence[dict]] = None,
    org: Optional[dict] = None,
) -> bytes:
    if org is None:
        org = await get_org_context()

    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Detailed Duty Ledger"
    hdr_fill = PatternFill("solid", fgColor="0F766E")
    hdr_font = Font(bold=True, color="FFFFFF", size=10)

    headers = [
        "Sl No", "Start Date", "End Date", "Duration (Days)", "Shift",
        "Patient (Client) Name", "Patient Phone", "Patient Address / Posted At",
        "Assigned Nurse / Staff", "Nurse Staff Code", "Branch", "Payment Model",
        "Payment Status", "Client Billed (INR)", "Staff Payout (INR)",
        "Engagement Expense (INR)", "Net Profit (INR)", "Margin %",
        "Duty Status", "Staff Response", "Work Completed At",
        "Payment Received At", "Payment Received By",
    ]
    ws1.append(headers)
    for c_idx in range(1, len(headers) + 1):
        cell = ws1.cell(row=1, column=c_idx)
        cell.fill = hdr_fill
        cell.font = hdr_font

    for idx, r in enumerate(items, start=1):
        ws1.append(
            [
                idx,
                r.get("start_date") or "",
                r.get("end_date") or "(ongoing)",
                r.get("duration_days") if r.get("duration_days") is not None else 1,
                r.get("shift_label") or _duty_shift_lbl(str(r.get("shift") or "")),
                r.get("customer_name") or "",
                r.get("customer_phone") or "",
                r.get("place_name") or r.get("address") or r.get("place_type") or "",
                r.get("employee_name") or "",
                r.get("employee_code") or "",
                r.get("location_name") or "",
                "Postpaid (In-hand Cash)" if r.get("payment_type") == "postpaid" else "Prepaid (Office Advance)",
                _duty_pay_lbl(r),
                r.get("customer_rate") or 0,
                r.get("employee_payout") or 0,
                r.get("other_expense") or 0,
                r.get("profit") or 0,
                r.get("margin_pct") or 0,
                r.get("status") or "",
                r.get("acceptance_status") or "",
                str(r.get("work_completed_at") or "")[:19],
                str(r.get("payment_received_at") or "")[:19],
                r.get("payment_received_by") or "",
            ]
        )

    widths = [7, 12, 12, 14, 14, 22, 15, 32, 22, 14, 16, 22, 22, 18, 18, 22, 18, 12, 14, 14, 20, 20, 20]
    for i, w in enumerate(widths, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w
    ws1.freeze_panes = "A2"

    ws2 = wb.create_sheet("Executive Summary")
    sum_rows: List[List[Any]] = [
        [f"{org['org_name'].upper()} — FINANCIAL & DUTY REPORT"],
        ["Reporting Period", f"{start} to {end}"],
        ["Branch", branch_name],
        ["Generated At", now_ist().strftime("%d/%m/%Y %I:%M %p IST")],
        [],
        ["EXECUTIVE FINANCIAL SUMMARY", "AMOUNT (INR)"],
    ]
    if summary:
        sum_rows.extend(
            [
                ["Total Duty Engagements", summary.get("total_duties", 0)],
                ["Total Client Billing (Revenue)", summary.get("total_billed", 0)],
                ["Total Nurse / Staff Payout", summary.get("total_staff_payout", 0)],
                ["Per-Duty Expenses", summary.get("duty_expenses", 0)],
                ["Operating / Office / Travel Expenses", summary.get("operating_expenses", 0)],
                ["Combined Total Expenses", summary.get("total_expenses", 0)],
                ["Net Company Profit", summary.get("total_profit", 0)],
                ["Overall Profit Margin (%)", f"{summary.get('overall_margin_pct', 0)}%"],
                [],
                ["PAYMENT MODEL BREAKDOWN", "AMOUNT (INR)"],
                ["Prepaid Engagements (Office Advance Paid)", summary.get("prepaid_total", 0)],
                ["Prepaid Engagements Count", summary.get("prepaid_count", 0)],
                ["Postpaid Cash Collected (Received by Nurse)", summary.get("postpaid_collected", 0)],
                ["Postpaid Pending Cash (Awaiting Collection)", summary.get("postpaid_pending", 0)],
                ["Postpaid Engagements Count", summary.get("postpaid_count", 0)],
            ]
        )
    for row in sum_rows:
        ws2.append(row)
    ws2.column_dimensions["A"].width = 42
    ws2.column_dimensions["B"].width = 24
    ws2["A1"].font = Font(bold=True, size=12)

    op_items = list(operating_expenses_items or [])
    if op_items:
        ws3 = wb.create_sheet("Operating Expenses")
        ws3.append(["Date", "Voucher No", "Category", "Staff", "Branch", "Note", "Amount (INR)"])
        for ex in op_items:
            ws3.append([
                ex.get("date") or "",
                ex.get("voucher_no") or "",
                str(ex.get("category") or "").replace("_", " ").title(),
                ex.get("employee_name") or "",
                ex.get("location_name") or "",
                ex.get("note") or "",
                ex.get("amount") or 0,
            ])
        for i, w in enumerate([14, 14, 22, 22, 18, 34, 16], start=1):
            ws3.column_dimensions[get_column_letter(i)].width = w

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


async def render_deployment_report_pdf(
    *,
    branches: Sequence[dict],
    totals: dict,
    org: Optional[dict] = None,
) -> bytes:
    """Render Landscape A4 Branch-wise Available Staff Deployment Report PDF."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    page_sz = landscape(A4)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=10 * mm,
        rightMargin=10 * mm,
        topMargin=21 * mm,
        bottomMargin=12 * mm,
        title="Branch-wise Available Staff Report",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle="Branch-wise Available Staff Report",
            right_title=f"Available: {totals.get('available_count', 0)} / {totals.get('total_staff', 0)}",
            right_sub=f"Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p IST')}",
            banner_color=C_PRIMARY,
        )

    story: List[Any] = [
        _p(
            f"Total Branches: {totals.get('branches', 0)}   |   Available Staff: {totals.get('available_count', 0)}   |   "
            f"On Duty: {totals.get('assigned_count', 0)}   |   Total Staff: {totals.get('total_staff', 0)}",
            st["bold"],
        ),
        Spacer(1, 3 * mm),
    ]

    # Grand-total summary
    g_cols = [avail_w * 0.36, avail_w * 0.22, avail_w * 0.14, avail_w * 0.14, avail_w * 0.14]
    g_rows: List[List[Any]] = [
        [_p("Branch", st["th"]), _p("City", st["th"]), _p("Total Staff", st["th_c"]), _p("On Duty", st["th_c"]), _p("Available", st["th_c"])]
    ]
    for b in branches:
        g_rows.append(
            [
                _p(f"{b['location_name']} ({b['location_code']})", st["bold_sm"]),
                _p(b.get("city") or "—", st["small"]),
                _p(str(b.get("total_staff", 0)), st["center"]),
                _p(str(b.get("assigned_count", 0)), ParagraphStyle("od", parent=st["center"], textColor=C_AMBER)),
                _p(str(b.get("available_count", 0)), ParagraphStyle("av", parent=st["center_bold"], textColor=C_PRIMARY)),
            ]
        )
    g_rows.append(
        [
            _p("TOTAL", st["bold_sm"]),
            _p(f"{len(branches)} branches", st["bold_sm"]),
            _p(str(totals.get("total_staff", 0)), st["center_bold"]),
            _p(str(totals.get("assigned_count", 0)), st["center_bold"]),
            _p(str(totals.get("available_count", 0)), st["center_bold"]),
        ]
    )
    gt = Table(g_rows, colWidths=g_cols, repeatRows=1)
    gt.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY),
                ("BACKGROUND", (0, -1), (-1, -1), C_ALT_ROW),
                ("GRID", (0, 0), (-1, -1), 0.4, C_BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.extend([gt, Spacer(1, 5 * mm)])

    # Per-branch available staff sections
    s_cols = [avail_w * 0.04, avail_w * 0.20, avail_w * 0.12, avail_w * 0.11, avail_w * 0.29, avail_w * 0.12, avail_w * 0.12]
    for b in branches:
        city_part = f" · {b['city']}" if b.get("city") else ""
        bar = Table(
            [
                [
                    _p(f"{b['location_name']} ({b['location_code']}){city_part}", st["th"]),
                    _p(f"Available: {b.get('available_count', 0)}   ·   On Duty: {b.get('assigned_count', 0)}   ·   Total: {b.get('total_staff', 0)}", st["th_r"]),
                ]
            ],
            colWidths=[avail_w * 0.55, avail_w * 0.45],
        )
        bar.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), C_PRIMARY), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
        story.append(bar)

        avail_list = b.get("available_staff") or []
        s_rows: List[List[Any]] = [
            [_p(h, st["th"]) for h in ("Sl", "Name", "Emp ID", "Category", "Address", "Phone", "Alt Phone")]
        ]
        if avail_list:
            for idx, emp in enumerate(avail_list, start=1):
                addr = ", ".join(str(x) for x in (emp.get("address"), emp.get("city"), emp.get("pincode")) if x) or "—"
                s_rows.append(
                    [
                        _p(str(idx), st["center"]),
                        _p(str(emp.get("name") or ""), st["bold_sm"]),
                        _p(str(emp.get("code") or "—"), st["small"]),
                        _p(str(emp.get("category") or "—"), st["small"]),
                        _p(addr, st["small"]),
                        _p(str(emp.get("phone") or "—"), st["small"]),
                        _p(str(emp.get("alt_phone") or "—"), st["small"]),
                    ]
                )
        else:
            s_rows.append([_p("—", st["center"]), _p("No staff available at this branch.", st["muted"]), "", "", "", "", ""])

        st_tbl = Table(s_rows, colWidths=s_cols, repeatRows=1)
        st_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]),
                    ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        story.extend([st_tbl, Spacer(1, 4 * mm)])

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


def render_duty_report_csv(items: List[dict]) -> bytes:
    """Server-generated UTF-8 CSV for detailed duty & profit report."""
    import csv

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Date Range",
            "Shift",
            "Duration (Days)",
            "Customer Name",
            "Customer Phone",
            "Staff Member",
            "Staff Code",
            "Posted Location",
            "Payment Model",
            "Payment Status",
            "Customer Fee (INR)",
            "Staff Payout (INR)",
            "Expenses (INR)",
            "Company Profit (INR)",
            "Margin %",
            "Status",
            "Completed At",
            "Payment Received At",
            "Payment Received By",
            "Branch",
        ]
    )
    for r in items:
        date_rng = f"{r.get('start_date', '')} -> {r['end_date'] if r.get('end_date') else '(ongoing)'}"
        writer.writerow(
            [
                date_rng,
                r.get("shift_label") or r.get("shift") or "",
                r.get("duration_days") if r.get("duration_days") is not None else 1,
                r.get("customer_name") or "",
                r.get("customer_phone") or "",
                r.get("employee_name") or "",
                r.get("employee_code") or "",
                r.get("place_name") or r.get("place_type") or "",
                r.get("payment_type") or "",
                r.get("payment_status") or "",
                r.get("customer_rate") or 0,
                r.get("employee_payout") or 0,
                r.get("other_expense") or 0,
                r.get("profit") or 0,
                f"{r.get('margin_pct') or 0}%",
                r.get("status") or "",
                r.get("work_completed_at") or "",
                r.get("payment_received_at") or "",
                r.get("payment_received_by") or "",
                r.get("location_name") or "",
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


async def render_customer_payments_report_pdf(
    data: dict,
    start: str,
    end: str,
    branch_name: str,
    org: Optional[dict] = None,
) -> bytes:
    """Server-generated Customer Billing vs Collection Report (A4 Portrait PDF)."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    page_sz = portrait(A4)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=21 * mm,
        bottomMargin=12 * mm,
        title="Customer Payment & Collection Report",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=f"Customer Collection Report · {branch_name}",
            right_title=f"Collection: {float(data.get('collection_rate_pct') or 0):.1f}%",
            right_sub=f"{format_slash_date(start)} - {format_slash_date(end)}",
            banner_color=C_DARK_BLUE,
        )

    story: List[Any] = []
    sum_rows = [
        [
            _p("Total Billed", st["th_c"]),
            _p("Cash Collected", st["th_c"]),
            _p("Outstanding Due", st["th_c"]),
            _p("Collection Rate", st["th_c"]),
        ],
        [
            _p(format_inr(data.get("total_billed", 0)), st["center_bold"]),
            _p(format_inr(data.get("total_paid", 0)), ParagraphStyle("cg", parent=st["center_bold"], textColor=C_PRIMARY)),
            _p(format_inr(data.get("total_pending", 0)), ParagraphStyle("cd", parent=st["center_bold"], textColor=C_ROSE)),
            _p(f"{float(data.get('collection_rate_pct') or 0):.1f}%", st["center_bold"]),
        ],
    ]
    st_tbl = Table(sum_rows, colWidths=[avail_w / 4.0] * 4)
    st_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_DARK_BLUE),
                ("BACKGROUND", (0, 1), (-1, 1), C_ALT_ROW),
                ("GRID", (0, 0), (-1, -1), 0.45, C_BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.extend([st_tbl, Spacer(1, 4 * mm)])

    customers = data.get("customers") or []
    cols = [avail_w * 0.24, avail_w * 0.14, avail_w * 0.11, avail_w * 0.13, avail_w * 0.13, avail_w * 0.13, avail_w * 0.12]
    rows: List[List[Any]] = [
        [
            _p("Customer", st["th"]),
            _p("Phone", st["th"]),
            _p("Bill No", st["th_c"]),
            _p("Invoiced", st["th_r"]),
            _p("Received", st["th_r"]),
            _p("Pending", st["th_r"]),
            _p("Status", st["th_c"]),
        ]
    ]
    for c in customers:
        b_lbl = f"#{c['bill_no_formatted']}" if c.get("bill_no_formatted") else "—"
        rows.append(
            [
                _p(str(c.get("customer_name") or ""), st["bold_sm"]),
                _p(str(c.get("phone") or "—"), st["small"]),
                _p(b_lbl, st["center"]),
                _p(format_inr(c.get("invoiced_amount") or 0), st["right"]),
                _p(format_inr(c.get("total_paid") or 0), st["right"]),
                _p(format_inr(c.get("pending") or 0), st["right"]),
                _p(str(c.get("status") or "pending").replace("_", " ").title(), st["center"]),
            ]
        )
    if not customers:
        rows.append([_p("—", st["small"]), _p("No customer records found.", st["muted"]), "", "", "", "", ""])

    tbl = Table(rows, colWidths=cols, repeatRows=1)
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_SLATE),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]),
                ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ]
        )
    )
    story.append(tbl)
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


def render_customer_payments_report_excel(
    data: dict,
    start: str,
    end: str,
    branch_name: str,
) -> bytes:
    """Server-generated Customer Billing & Collection Excel (.xlsx)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customer Payments"

    headers = ["Customer", "Phone", "Bill No", "Invoiced (INR)", "Received (INR)", "Outstanding (INR)", "Status", "Payments", "Last Payment"]
    ws.append([f"Customer Collection Report · {branch_name} ({start} to {end})"])
    ws.append(headers)
    for cell in ws[2]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="0B4A8B", end_color="0B4A8B", fill_type="solid")
        cell.alignment = Alignment(horizontal="center")

    for c in data.get("customers") or []:
        ws.append(
            [
                c.get("customer_name") or "",
                c.get("phone") or "",
                f"#{c['bill_no_formatted']}" if c.get("bill_no_formatted") else "",
                int(c.get("invoiced_amount") or 0),
                int(c.get("total_paid") or 0),
                int(c.get("pending") or 0),
                str(c.get("status") or ""),
                int(c.get("payment_count") or 0),
                str(c.get("last_payment") or ""),
            ]
        )

    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = max((len(str(cell.value or "")) for cell in col), default=10)
        ws.column_dimensions[col_letter].width = min(max_len + 4, 36)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


async def render_staff_distribution_pdf(
    data: dict,
    branch_name: str,
    org: Optional[dict] = None,
) -> bytes:
    """Server-generated Staff Distribution, Active Engagements & Vacancy Report (A4 Portrait PDF)."""
    if org is None:
        org = await get_org_context()
    st = _styles()

    buf = io.BytesIO()
    page_sz = portrait(A4)
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_sz,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=21 * mm,
        bottomMargin=12 * mm,
        title="Staff Distribution & Vacancy Report",
    )
    avail_w = page_sz[0] - doc.leftMargin - doc.rightMargin

    def _on_page(canvas, d):
        _draw_banner_canvas(
            canvas,
            d,
            org_name=org["org_name"],
            subtitle=f"Staff Distribution & Vacancy Report · {branch_name}",
            right_title=f"Free: {data.get('free_staff_count', 0)} / {data.get('total_staff', 0)}",
            right_sub=f"Generated: {now_ist().strftime('%d/%m/%Y %I:%M %p IST')}",
            banner_color=C_PRIMARY,
        )

    story: List[Any] = []
    sum_rows = [
        [_p("Total Staff", st["th_c"]), _p("Assigned", st["th_c"]), _p("Free / Vacant", st["th_c"]), _p("Active Customers", st["th_c"])],
        [
            _p(str(data.get("total_staff", 0)), st["center_bold"]),
            _p(str(data.get("assigned_staff", 0)), st["center_bold"]),
            _p(str(data.get("free_staff_count", 0)), ParagraphStyle("fr", parent=st["center_bold"], textColor=C_PRIMARY)),
            _p(str(data.get("total_customers", 0)), st["center_bold"]),
        ],
    ]
    st_tbl = Table(sum_rows, colWidths=[avail_w / 4.0] * 4)
    st_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY),
                ("BACKGROUND", (0, 1), (-1, 1), C_ALT_ROW),
                ("GRID", (0, 0), (-1, -1), 0.45, C_BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.extend([st_tbl, Spacer(1, 4 * mm)])

    story.append(_p("ACTIVE CUSTOMER ENGAGEMENTS", st["bold"]))
    story.append(Spacer(1, 1.5 * mm))
    c_cols = [avail_w * 0.26, avail_w * 0.16, avail_w * 0.28, avail_w * 0.30]
    c_rows: List[List[Any]] = [
        [_p("Customer", st["th"]), _p("Phone", st["th"]), _p("Address", st["th"]), _p("Assigned Staff", st["th"])]
    ]
    for c in data.get("customers") or []:
        staff_str = ", ".join(f"{s['employee_name']} ({s.get('shift', '')})" for s in (c.get("staff") or [])) or "—"
        c_rows.append(
            [
                _p(str(c.get("customer_name") or ""), st["bold_sm"]),
                _p(str(c.get("phone") or "—"), st["small"]),
                _p(str(c.get("address") or "—"), st["small"]),
                _p(staff_str, st["small"]),
            ]
        )
    if not (data.get("customers") or []):
        c_rows.append([_p("—", st["small"]), _p("No active customer assignments.", st["muted"]), "", ""])
    c_tbl = Table(c_rows, colWidths=c_cols, repeatRows=1)
    c_tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_SLATE), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5)]))
    story.extend([c_tbl, Spacer(1, 4 * mm)])

    free_list = data.get("free_staff") or []
    story.append(_p(f"FREE / AVAILABLE STAFF ({len(free_list)})", st["bold"]))
    story.append(Spacer(1, 1.5 * mm))
    f_cols = [avail_w * 0.08, avail_w * 0.36, avail_w * 0.28, avail_w * 0.28]
    f_rows: List[List[Any]] = [[_p("Sl", st["th_c"]), _p("Staff Name", st["th"]), _p("Category", st["th"]), _p("Phone", st["th"])]]
    for idx, emp in enumerate(free_list, start=1):
        f_rows.append(
            [
                _p(str(idx), st["center"]),
                _p(str(emp.get("name") or ""), st["bold_sm"]),
                _p(str(emp.get("category") or "—"), st["small"]),
                _p(str(emp.get("phone") or "—"), st["small"]),
            ]
        )
    if not free_list:
        f_rows.append([_p("—", st["center"]), _p("All active staff are currently deployed.", st["muted"]), "", ""])
    f_tbl = Table(f_rows, colWidths=f_cols, repeatRows=1)
    f_tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PRIMARY), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, C_LIGHT_BG]), ("GRID", (0, 0), (-1, -1), 0.35, C_BORDER), ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5)]))
    story.append(f_tbl)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


def render_activity_logs_csv(items: Sequence[Any]) -> bytes:
    """Server-generated UTF-8 CSV export for admin audit logs."""
    import csv

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Time (UTC)", "User", "Action", "Entity", "Description", "IP"])
    for l in items:
        created = getattr(l, "created_at", None)
        created_str = created.isoformat() if created else ""
        writer.writerow(
            [
                created_str,
                getattr(l, "user_email", "") or "",
                str(getattr(l, "action", "") or ""),
                getattr(l, "entity", "") or "",
                getattr(l, "description", "") or "",
                getattr(l, "ip_address", "") or "",
            ]
        )
    return buf.getvalue().encode("utf-8-sig")
