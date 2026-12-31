"""PDF generation service — ported from Bill-of-Quantity/src/infrastructure/pdf/pdf_service.py."""
from __future__ import annotations

import io
import logging
import os
import re
from xml.sax.saxutils import escape
from typing import Any

from .rounding import compute_round_off

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image

logger = logging.getLogger(__name__)

_LOGO_PATH = os.path.join(os.path.dirname(__file__), "static", "esafe.png")


def _extract_item_height(specs: list[dict[str, Any]]) -> str:
    """Return the height specification value for an offer item, if present."""
    if not specs:
        return ""
    by_name: dict[str, str] = {}
    for s in specs:
        name = str(s.get("spec_name") or "").strip().lower()
        val = str(s.get("value") or "").strip()
        if name and val:
            by_name[name] = val

    preferred = (
        "height",
        "total height",
        "working platform height",
        "maximum working height",
        "maximum working platform height",
        "platform height",
        "total extendable height",
        "total extendable length",
        "total closed height",
    )
    for key in preferred:
        if key in by_name:
            return by_name[key]

    for name, val in by_name.items():
        if "height" in name:
            return val
    return ""


def resolve_pi_item_description(item: dict[str, Any]) -> str:
    """
    Replace model height placeholders (e.g. 'ES-SSL-H*' or 'ES-FL-H') with the
    item's actual height specification from the offer, if available.
    """
    desc = str(item.get("description") or "").strip()
    if not desc:
        return ""
    height = _extract_item_height(item.get("specifications") or [])
    if not height:
        return desc
    resolved = re.sub(r"(-)\s*H\*(?!\w)", lambda m: m.group(1) + height, desc)
    if resolved == desc:
        resolved = re.sub(r"(-)\s*H(?=\s|$)", lambda m: m.group(1) + height, desc)
    return resolved


def compute_pi_totals(offer: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, float]:
    """
    Compute Performa Invoice figures rounded to 2 dp per row, then round the
    final invoice value up to the next whole rupee via compute_round_off(..., 'up').
    """
    subtotal = round(
        sum(
            float(
                it.get("total_price")
                if it.get("total_price") is not None
                else int(it.get("quantity") or 1) * float(it.get("unit_price") or 0)
            )
            for it in items
        ),
        2,
    )
    packing_pct = float(offer.get("packing_charges_pct") or 0)
    freight = round(float(offer.get("freight_charges") or 0), 2)
    _gst = offer.get("gst_pct")
    gst_pct = float(_gst if _gst is not None else 18)

    packing_amt = round(subtotal * (packing_pct / 100.0), 2)
    assessable = round(subtotal + packing_amt + freight, 2)
    gst_amt = round(assessable * (gst_pct / 100.0), 2)
    raw_total = round(assessable + gst_amt, 2)
    round_off = compute_round_off(raw_total, "up")
    grand_total = round(raw_total + round_off, 2)
    return {
        "subtotal": subtotal,
        "packing_pct": packing_pct,
        "packing_amt": packing_amt,
        "freight": freight,
        "assessable": assessable,
        "gst_pct": gst_pct,
        "gst_amt": gst_amt,
        "raw_total": raw_total,
        "round_off": round_off,
        "grand_total": grand_total,
    }


class PDFGenerationService:
    def __init__(self, logo_path: str = _LOGO_PATH):
        self.logo_path = logo_path
        self.styles = getSampleStyleSheet()
        self._setup_custom_styles()

    def _setup_custom_styles(self) -> None:
        self.title_style = ParagraphStyle(
            name="TitleStyle",
            fontSize=16,
            alignment=1,
            fontName="Helvetica-Bold",
            textColor=colors.black,
            spaceAfter=4,
        )
        self.header_style = ParagraphStyle(
            name="HeaderStyle",
            fontSize=9,
            fontName="Helvetica-Bold",
            textColor=colors.black,
        )
        self.normal_style = ParagraphStyle(
            name="NormalStyle",
            fontSize=9,
            fontName="Helvetica",
            textColor=colors.black,
        )

    # ------------------------------------------------------------------
    # Public: Purchase Order PDF
    # ------------------------------------------------------------------

    def generate_purchase_order_pdf(self, data: dict[str, Any]) -> io.BytesIO:
        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            leftMargin=24,
            rightMargin=24,
            topMargin=24,
            bottomMargin=24,
        )
        shop_floor = data.get("Variant") == "shop-floor"
        elements: list = []
        self._add_combined_header(elements, data)
        title_text = "<b>SHOP FLOOR PURCHASE ORDER</b>" if shop_floor else "<b>PURCHASE ORDER</b>"
        title = Paragraph(title_text, self.title_style)
        title.hAlign = "CENTER"
        elements.append(title)
        elements.append(Spacer(1, 8))
        self._add_vendor_details(elements, data)
        self._add_materials_table(elements, data, shop_floor=shop_floor)
        if not shop_floor:
            self._add_comments_section(elements, data)
        self._add_signature_line(elements)
        pdf.build(elements)
        buffer.seek(0)
        logger.info("Generated PDF for PO: %s", data.get("PurchaseNumber"))
        return buffer

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _fmt_date(self, raw: Any) -> str:
        if not raw:
            return ""
        if hasattr(raw, "strftime"):
            return raw.strftime("%B %d, %Y")
        if isinstance(raw, str) and raw:
            try:
                from datetime import datetime
                return datetime.strptime(raw, "%Y-%m-%d").strftime("%B %d, %Y")
            except ValueError:
                pass
        return str(raw)

    def _add_combined_header(self, elements: list, data: dict[str, Any]) -> None:
        # Resolve logo path at render time; fall back gracefully if missing.
        resolved_logo = os.path.realpath(self.logo_path)
        if os.path.isfile(resolved_logo):
            logo_cell: Any = Image(resolved_logo, width=100, height=50)
        else:
            logo_cell = Paragraph("<b>E-SAFE</b>", self.title_style)

        po_details_data = [
            [Paragraph("DATE", self.header_style), data.get("PurchaseDate", "")],
            [Paragraph("PO #", self.header_style), data.get("PurchaseNumber", "")],
            [Paragraph("EXPECTED DELIVERY DATE", self.header_style),
             self._fmt_date(data.get("PurchaseOrderDeliveryDate")) or "Not specified"],
        ]
        actual = self._fmt_date(data.get("ActualDeliveryDate"))
        if actual:
            po_details_data.append([Paragraph("ACTUAL DELIVERY DATE", self.header_style), actual])
        bills = data.get("BillNumbers", "")
        if bills and bills.strip():
            bill_list = [b.strip() for b in bills.split(",") if b.strip()]
            if bill_list:
                po_details_data.append([Paragraph("BILL NUMBERS", self.header_style), ", ".join(bill_list)])

        po_details_table = Table(po_details_data, colWidths=[150, 230])
        po_details_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ("TEXTCOLOR", (0, 0), (-1, -1), colors.black),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 10),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
        ]))

        header_table = Table([[logo_cell, po_details_table]], colWidths=[140, 380])
        header_table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (0, 0), (0, 0), "LEFT"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ]))
        elements.append(header_table)
        elements.append(Spacer(1, 10))

    def _add_vendor_details(self, elements: list, data: dict[str, Any]) -> None:
        vendor_header_style = ParagraphStyle(
            name="VendorHeaderStyle",
            fontSize=10,
            fontName="Helvetica-Bold",
            textColor=colors.black,
            alignment=1,
        )
        vendor_data = [
            [Paragraph("<b>VENDOR</b>", vendor_header_style)],
            [Paragraph(data.get("Vendor Name", ""), self.normal_style)],
            [Paragraph(data.get("Vendor Address", ""), self.normal_style)],
            [Paragraph(f"Phone: {data.get('Vendor Phone', '')}", self.normal_style)],
            [Paragraph(f"Vendor GSTIN Number: {data.get('Vendor GSTIN Number', 'N/A')}", self.normal_style)],
        ]
        vendor_table = Table(vendor_data, colWidths=[250])
        vendor_table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("BACKGROUND", (0, 0), (0, 0), colors.white),
            ("TEXTCOLOR", (0, 0), (0, 0), colors.black),
            ("FONTNAME", (0, 0), (0, 0), "Helvetica-Bold"),
            ("BACKGROUND", (0, 1), (0, -1), colors.white),
            ("TEXTCOLOR", (0, 1), (0, -1), colors.black),
        ]))

        ship_to_data = [
            [Paragraph("<b>SHIP TO</b>", vendor_header_style)],
            [Paragraph("E-SAFE Enterprises, 08AACFE4028Q1Z5", self.normal_style)],
            [Paragraph("+91-9773313466, accounts@esafe.co.in", self.normal_style)],
            [Paragraph("G-176, Boranada Industrial Area", self.normal_style)],
            [Paragraph("Jodhpur, Rajasthan, India, 342012", self.normal_style)],
        ]
        ship_to_table = Table(ship_to_data, colWidths=[250])
        ship_to_table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("BACKGROUND", (0, 0), (0, 0), colors.white),
            ("TEXTCOLOR", (0, 0), (0, 0), colors.black),
            ("FONTNAME", (0, 0), (0, 0), "Helvetica-Bold"),
            ("BACKGROUND", (0, 1), (0, -1), colors.white),
            ("TEXTCOLOR", (0, 1), (0, -1), colors.black),
        ]))

        combined = Table([[vendor_table, ship_to_table]], colWidths=[250, 250])
        combined.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        elements.append(combined)
        elements.append(Spacer(1, 8))

    def _add_materials_table(self, elements: list, data: dict[str, Any], shop_floor: bool = False) -> None:
        materials = data.get("Materials", [])
        if not materials:
            elements.append(Paragraph("No materials specified", self.normal_style))
            return

        elements.append(Paragraph("<b>Materials</b>", self.header_style))
        elements.append(Spacer(1, 6))

        if shop_floor:
            rows = [[
                Paragraph("<b>ITEM #</b>", self.header_style),
                Paragraph("<b>DESCRIPTION</b>", self.header_style),
                Paragraph("<b>LENGTH/WEIGHT/NOS</b>", self.header_style),
                Paragraph("<b>UNIT</b>", self.header_style),
            ]]
            for i, mat in enumerate(materials, start=1):
                qty = float(mat.get("length_weight_nos", 0))
                comment = mat.get("comment", "")
                name = mat.get("name", "")
                desc_text = (
                    f"{name}<br/><font size=8 color='grey'><i>Note: {comment}</i></font>"
                    if comment else name
                )
                rows.append([
                    str(i),
                    Paragraph(desc_text, self.normal_style),
                    str(qty) if qty > 0 else "N/A",
                    mat.get("unit", "Nos"),
                ])
            n = len(materials)
            tbl = Table(rows, colWidths=[40, 290, 130, 60])
            tbl.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.white),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("BACKGROUND", (0, 1), (-1, n), colors.white),
                ("ALIGN", (0, 1), (0, n), "CENTER"),
                ("ALIGN", (1, 1), (1, n), "LEFT"),
                ("ALIGN", (2, 1), (-1, n), "CENTER"),
            ]))
            elements.append(tbl)
            elements.append(Spacer(1, 8))
            return

        rows = [
            [
                Paragraph("<b>ITEM #</b>", self.header_style),
                Paragraph("<b>DESCRIPTION</b>", self.header_style),
                Paragraph("<b>LENGTH/WEIGHT/NOS</b>", self.header_style),
                Paragraph("<b>UNIT</b>", self.header_style),
                Paragraph("<b>UNIT PRICE</b>", self.header_style),
                Paragraph("<b>TOTAL</b>", self.header_style),
            ]
        ]

        for i, mat in enumerate(materials, start=1):
            qty = float(mat.get("length_weight_nos", 0))
            cost = float(mat.get("per_unit_cost", 0))
            comment = mat.get("comment", "")
            name = mat.get("name", "")
            desc_text = (
                f"{name}<br/><font size=8 color='grey'><i>Note: {comment}</i></font>"
                if comment
                else name
            )
            rows.append([
                str(i),
                Paragraph(desc_text, self.normal_style),
                str(qty) if qty > 0 else "N/A",
                mat.get("unit", "Nos"),
                f"Rs.{cost:.2f}",
                f"Rs.{qty * cost:.2f}",
            ])

        subtotal = sum(
            float(m.get("length_weight_nos", 0)) * float(m.get("per_unit_cost", 0))
            for m in materials
        )
        extra_costs = data.get("AdditionalCosts") or []
        extra_total = sum(float(ec.get("amount", 0)) for ec in extra_costs)

        # Always a percentage, never a fraction. The old "if > 1, divide by 100"
        # guess was meant to tolerate either form, but every gst_rate in the
        # table is a whole percentage, and the guess silently turned the real
        # rates at or below 1% (0.25%, 1%) into 25% and 100%.
        gst_pct = float(data.get("PurchaseGST", 18))
        gst_base = subtotal + extra_total
        gst_amt = gst_base * (gst_pct / 100.0)
        round_off = float(data.get("RoundOff") or 0)
        total = gst_base + gst_amt + round_off

        n = len(materials)
        subtotal_row = n + 1
        extra_row_start = n + 2
        gst_row = n + 2 + len(extra_costs)
        # The round-off row sits between GST and TOTAL, and only when applied.
        has_round_off = round(round_off, 2) != 0
        total_row = gst_row + (2 if has_round_off else 1)

        rows.append(["SUBTOTAL", "", "", "", "", f"Rs.{subtotal:.2f}"])
        for ec in extra_costs:
            rows.append([ec.get("label", "Extra Cost"), "", "", "", "", f"Rs.{float(ec.get('amount', 0)):.2f}"])
        # :g, not int() — a 17.5% rate must not print as "17%".
        rows.append([f"GST ({gst_pct:g}%)", "", "", "", "", f"Rs.{gst_amt:.2f}"])
        if has_round_off:
            rows.append(["ROUND OFF", "", "", "", "", f"Rs.{round_off:+.2f}"])
        rows.append(["TOTAL", "", "", "", "", f"Rs.{total:.2f}"])

        tbl = Table(rows, colWidths=[40, 200, 80, 60, 70, 70])
        styles = [
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (0, 0), (-1, 0), "CENTER"),
            ("BACKGROUND", (0, 1), (-1, n), colors.white),
            ("ALIGN", (0, 1), (0, n), "CENTER"),
            ("ALIGN", (1, 1), (1, n), "LEFT"),
            ("ALIGN", (2, 1), (-1, n), "CENTER"),
            ("BACKGROUND", (0, subtotal_row), (-1, total_row), colors.white),
            ("FONTNAME", (0, subtotal_row), (-1, total_row), "Helvetica-Bold"),
            ("SPAN", (0, subtotal_row), (4, subtotal_row)),
            ("SPAN", (0, gst_row), (4, gst_row)),
            ("SPAN", (0, total_row), (4, total_row)),
            ("ALIGN", (0, subtotal_row), (4, total_row), "CENTER"),
            ("ALIGN", (5, subtotal_row), (5, total_row), "CENTER"),
            ("BACKGROUND", (0, total_row), (-1, total_row), colors.lightgrey),
            ("LINEABOVE", (0, total_row), (-1, total_row), 2, colors.black),
        ]
        for i in range(len(extra_costs)):
            styles.append(("SPAN", (0, extra_row_start + i), (4, extra_row_start + i)))
        if has_round_off:
            styles.append(("SPAN", (0, gst_row + 1), (4, gst_row + 1)))
        tbl.setStyle(TableStyle(styles))
        elements.append(tbl)
        elements.append(Spacer(1, 8))

    def _add_comments_section(self, elements: list, data: dict[str, Any]) -> None:
        comments = data.get("Comments", "Thank you for your business.")
        delivery_text = self._format_delivery_details(data.get("DeliveryDetails", {}))
        full = f"{comments}\n\n{delivery_text}" if delivery_text else comments

        comments_table = Table(
            [[Paragraph("<b>Comments or Special Instructions</b>", self.header_style)],
             [Paragraph(full, self.normal_style)]],
            colWidths=[520],
        )
        comments_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, 0), colors.white),
            ("TEXTCOLOR", (0, 0), (0, 0), colors.black),
            ("FONTNAME", (0, 0), (0, 0), "Helvetica-Bold"),
            ("BACKGROUND", (0, 1), (0, 1), colors.white),
            ("TEXTCOLOR", (0, 1), (0, 1), colors.black),
            ("GRID", (0, 0), (0, 1), 1, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        elements.append(comments_table)
        elements.append(Spacer(1, 8))

    def _format_delivery_details(self, details: Any) -> str:
        if not details or not isinstance(details, dict):
            return ""
        labels = {
            "payment": "Payment Terms",
            "transportation": "Transportation",
            "terms": "Delivery Terms",
            "address": "Delivery Address",
            "other": "Other Instructions",
        }
        parts = [
            f"• {labels.get(k, k.title())}: {v}"
            for k, v in details.items()
            if v and str(v).strip()
        ]
        if parts:
            return "<b>Delivery &amp; Payment Details:</b><br/>" + "<br/>".join(parts)
        return ""

    def _add_signature_line(self, elements: list) -> None:
        sig_table = Table(
            [["Signature:_______________________________________", "Date:_______________________"]],
            colWidths=[350, 150],
        )
        sig_table.setStyle(TableStyle([
            ("ALIGN", (0, 0), (0, 0), "LEFT"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ]))
        elements.append(sig_table)

    # ------------------------------------------------------------------
    # Public: Work Order PDF
    # ------------------------------------------------------------------

    def generate_work_order_pdf(self, data: dict[str, Any]) -> io.BytesIO:
        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            leftMargin=36,
            rightMargin=36,
            topMargin=36,
            bottomMargin=36,
        )
        elements: list = []
        self._add_wo_header(elements, data)
        self._add_wo_products_table(elements, data)
        self._add_signature_line(elements)
        pdf.build(elements)
        buffer.seek(0)
        logger.info("Generated PDF for WO: %s", data.get("work_order_number"))
        return buffer

    def _add_wo_header(self, elements: list, data: dict[str, Any]) -> None:
        from reportlab.lib.enums import TA_CENTER
        resolved_logo = os.path.realpath(self.logo_path)
        if os.path.isfile(resolved_logo):
            logo_cell: Any = Image(resolved_logo, width=100, height=50)
        else:
            logo_cell = Paragraph("<b>E-SAFE</b>", self.title_style)

        title_style = ParagraphStyle(
            "WOTitle", fontSize=14, fontName="Helvetica-Bold", alignment=TA_CENTER, spaceAfter=6
        )

        details_rows: list = [
            [Paragraph("<b>WORK ORDER</b>", title_style), ""],
            [Paragraph("WO NUMBER", self.header_style), str(data.get("work_order_number", "") or "")],
            [Paragraph("PO NUMBER", self.header_style), str(data.get("po_number", "") or "")],
            [Paragraph("PO DATE", self.header_style), str(data.get("po_date", "") or "")],
            [Paragraph("PARTY NAME", self.header_style), str(data.get("party_name", "") or "")],
        ]
        delivery = self._fmt_date(data.get("delivery_date"))
        if delivery:
            details_rows.append([Paragraph("DELIVERY DATE", self.header_style), delivery])

        details_tbl = Table(details_rows, colWidths=[130, 270])
        details_tbl.setStyle(TableStyle([
            ("SPAN", (0, 0), (1, 0)),
            ("ALIGN", (0, 0), (1, 0), "CENTER"),
            ("FONTNAME", (0, 0), (1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (1, 0), 12),
            ("TOPPADDING", (0, 0), (1, 0), 6),
            ("BOTTOMPADDING", (0, 0), (1, 0), 6),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("BACKGROUND", (0, 1), (0, -1), colors.lightgrey),
            ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("FONTSIZE", (0, 1), (-1, -1), 9),
        ]))

        header_table = Table([[logo_cell, details_tbl]], colWidths=[140, 400])
        header_table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (0, 0), (0, 0), "LEFT"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ]))
        elements.append(header_table)
        elements.append(Spacer(1, 16))

    def _add_wo_products_table(self, elements: list, data: dict[str, Any]) -> None:
        products = data.get("products", [])
        if not products:
            elements.append(Paragraph("No products specified", self.normal_style))
            return

        elements.append(Paragraph("<b>Products</b>", self.header_style))
        elements.append(Spacer(1, 12))

        prod_rows = [["PRODUCT NAME", "QUANTITY", "PRODUCT CODE"]]
        for p in products:
            prod_rows.append([
                p.get("name", ""),
                str(p.get("quantity", "")),
                p.get("product_code") or "N/A",
            ])

        prod_tbl = Table(prod_rows, colWidths=[200, 80, 240])
        prod_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 10),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 12),
            ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("ALIGN", (1, 1), (1, -1), "RIGHT"),
        ]))
        elements.append(prod_tbl)
        elements.append(Spacer(1, 20))

        # Material requirements
        materials = data.get("materials", [])
        if not materials:
            return

        elements.append(Paragraph("<b>Material Requirements</b>", self.header_style))
        elements.append(Spacer(1, 12))

        mat_rows = [["MATERIAL", "SECTION SIZE", "UNIT", "QTY PER UNIT", "TOTAL REQUIRED"]]
        for mat in materials:
            ss = mat.get("section_size", 0) or 0
            ss_display = str(int(ss)) if ss > 0 and ss == int(ss) else (str(ss) if ss > 0 else "-")
            mat_rows.append([
                Paragraph(mat.get("name", ""), self.normal_style),
                ss_display,
                mat.get("unit", "Nos"),
                str(mat.get("quantity_per_unit", 0)),
                str(mat.get("total_required", 0)),
            ])

        mat_tbl = Table(mat_rows, colWidths=[175, 85, 55, 110, 110])
        mat_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 10),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 12),
            ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("ALIGN", (3, 1), (-1, -1), "RIGHT"),
        ]))
        elements.append(mat_tbl)
        elements.append(Spacer(1, 12))

    # ------------------------------------------------------------------
    # Public: Offer / Quotation PDF  (E-Safe format)
    # ------------------------------------------------------------------

    def generate_offer_pdf(self, data: dict[str, Any], variant: str = "normal") -> io.BytesIO:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_JUSTIFY
        from datetime import date as _date

        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=0.5 * inch,
            rightMargin=0.5 * inch,
            topMargin=0.5 * inch,
            bottomMargin=0.5 * inch,
        )
        elements: list = []

        # ── styles ────────────────────────────────────────────────────
        normal_st = ParagraphStyle("OfNormal", fontSize=11, fontName="Helvetica",
                                   spaceAfter=1, alignment=TA_JUSTIFY)
        no_space_st = ParagraphStyle("OfNoSpace", fontSize=11, fontName="Helvetica",
                                     spaceAfter=0, alignment=TA_JUSTIFY)
        justify_st = ParagraphStyle("OfJustify", fontSize=11, fontName="Helvetica",
                                    spaceAfter=1, alignment=TA_JUSTIFY)
        header_cell_st = ParagraphStyle("OfHdrCell", fontSize=9, fontName="Helvetica-Bold",
                                        alignment=TA_CENTER)
        desc_st = ParagraphStyle("OfItemDesc", fontSize=9, fontName="Helvetica",
                                 leading=11, leftIndent=2, rightIndent=2, spaceAfter=2)

        # ── logo + company header ─────────────────────────────────────
        resolved = os.path.realpath(self.logo_path)
        company_info_html = (
            "<b>E-SAFE ENTERPRISES</b><br/>"
            "G-176, Boranada Industrial Park, Jodhpur-342012 (RAJ.)<br/>"
            "PHONE: +91291 2944321 MOBILE: +91 94133 24321<br/>"
            "email: esafe@esafe.co.in VISIT US: www.esafe.co.in<br/>"
            "<b>GSTN 08AACFE4028Q1Z5</b>"
        )
        ci_style = ParagraphStyle("OfCI", fontSize=10, fontName="Helvetica",
                                  spaceAfter=4, alignment=TA_LEFT, leading=12)
        if os.path.isfile(resolved):
            logo_cell: Any = Image(resolved, width=2 * inch, height=0.85 * inch)
            hdr_data = [[logo_cell, Paragraph(company_info_html, ci_style)]]
            hdr_tbl = Table(hdr_data, colWidths=[2.5 * inch, 5 * inch])
            hdr_tbl.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, 0), 0),
                ("RIGHTPADDING", (0, 0), (0, 0), 10),
                ("LEFTPADDING", (1, 0), (1, 0), 10),
                ("RIGHTPADDING", (1, 0), (1, 0), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
        else:
            ci_center = ParagraphStyle("OfCIC", fontSize=10, fontName="Helvetica",
                                       spaceAfter=4, alignment=TA_CENTER, leading=12)
            hdr_data = [[Paragraph(company_info_html, ci_center)]]
            hdr_tbl = Table(hdr_data, colWidths=[7.5 * inch])
            hdr_tbl.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ]))
        elements.append(hdr_tbl)
        elements.append(Spacer(1, 8))

        # ── offer number / date ───────────────────────────────────────
        offer_number = data.get("offer_number") or f"OFF-{data.get('id', 'XXX')}"
        raw_date = data.get("offer_date")
        if hasattr(raw_date, "strftime"):
            offer_date_str = raw_date.strftime("%d-%m-%Y")
        elif isinstance(raw_date, str) and raw_date:
            try:
                from datetime import datetime as _dt
                offer_date_str = _dt.strptime(raw_date[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
            except ValueError:
                offer_date_str = raw_date
        else:
            offer_date_str = _date.today().strftime("%d-%m-%Y")

        elements.append(Paragraph(f"<b>{escape(offer_number)} Dated: {offer_date_str}</b>", normal_st))
        elements.append(Spacer(1, 4))

        # ── To, section ───────────────────────────────────────────────
        elements.append(Paragraph("<b>To,</b>", no_space_st))
        elements.append(Paragraph(escape(str(data.get("company_name") or "")), no_space_st))
        address = str(data.get("company_address") or "")
        for line in [ln.strip() for ln in address.split("\n") if ln.strip()]:
            elements.append(Paragraph(escape(line), no_space_st))
        elements.append(Spacer(1, 6))

        # ── Reference / Kind Attn / Contact ──────────────────────────
        offer_id = data.get("id") or "XXX"
        year = _date.today().strftime("%Y")
        # Use enquiry reference_number if present (matches original behaviour)
        ref_no = (
            str(data.get("enquiry_reference_number") or "").strip()
            or f"ESE/QUO/{offer_id}/{year}"
        )
        attn = str(data.get("contact_person") or "N/A")
        phone = str(data.get("company_phone") or "N/A")
        email_val = str(data.get("company_email") or "N/A")

        elements.append(Paragraph(f"<b>Reference No:</b> {escape(ref_no)}", no_space_st))
        elements.append(Paragraph(f"<b>Kind Attn:</b> {escape(attn)}", no_space_st))
        elements.append(Paragraph(
            f"<b>Mobile No.:</b> {escape(phone)} | <b>Email id:</b> {escape(email_val)}",
            normal_st,
        ))
        elements.append(Spacer(1, 6))

        # ── Greeting / intro ──────────────────────────────────────────
        elements.append(Paragraph("<b>Dear Sir,</b>", no_space_st))
        elements.append(Paragraph(
            "We thank you for your valued enquiry and confidence in E-Safe Range of Products.",
            no_space_st,
        ))
        elements.append(Paragraph(
            "At E-Safe \"Taking Care of Your Safety\" is more than a motto - It's our Mission. "
            "Whether you are working at any Height, work confidently with E-Safe. From Ladders to "
            "Fall Protection, E-Safe offer a range of Climbing and safety equipments which are "
            "engineered to provide maximum stability, safety and comfort at every height. Our "
            "products are designed to be used anywhere from home to the most demanding job sites.",
            justify_st,
        ))
        elements.append(Spacer(1, 6))

        # ── currency symbol ───────────────────────────────────────────
        currency = str(data.get("currency") or "INR")
        _sym_map = {
            "INR": "Rs.", "Rs.": "Rs.", "Rs": "Rs.",
            "USD": "$", "$": "$",
            "EUR": "€", "€": "€",
        }
        sym = _sym_map.get(currency, currency)

        is_tender = (variant == "tender")

        # ── items table ───────────────────────────────────────────────
        items = data.get("items") or []
        rows: list = [[
            Paragraph("SN", header_cell_st),
            Paragraph("Item Description", header_cell_st),
            Paragraph("Unit", header_cell_st),
            Paragraph("Qty", header_cell_st),
            Paragraph(f"Rate in {sym}<br/>Per Unit", header_cell_st),
            Paragraph("Total<br/>Amount", header_cell_st),
        ]]

        for i, item in enumerate(items, 1):
            qty = int(item.get("quantity") or 1)
            up = float(item.get("unit_price") or 0)
            tp = float(item.get("total_price") or qty * up)
            # Bold product name
            desc_html = f"<b>{escape(str(item.get('description') or ''))}</b>"
            # Definition (if stored on item)
            definition = str(item.get("definition") or "").strip()
            if definition:
                desc_html += f"<br/>{escape(definition)}"
            # Specifications — model number always last
            specs = [s for s in (item.get("specifications") or []) if str(s.get("value") or "").strip()]
            if specs:
                specs = sorted(specs, key=lambda s: (9999 if s.get("display_order") is None else s["display_order"], s.get("spec_name") or ""))
                desc_html += "<br/>Specifications:"
                for s in specs:
                    desc_html += (
                        f"<br/>• {escape(str(s.get('spec_name') or ''))}: "
                        f"{escape(str(s.get('value')))}"
                    )
            # Tender mode: hide actual prices, show "Offered"
            rate_cell = "Offered" if is_tender else f"{sym} {up:,.2f}"
            total_cell = "Offered" if is_tender else f"{sym} {tp:,.2f}"
            rows.append([
                str(i),
                Paragraph(desc_html, desc_st),
                str(item.get("unit") or "PC"),
                str(qty),
                rate_cell,
                total_cell,
            ])

        breakdown_start = len(rows)

        if not is_tender:
            # cost breakdown rows (normal offer only)
            subtotal = float(data.get("subtotal") or 0)
            packing_pct = float(data.get("packing_charges_pct") or 0)
            freight = float(data.get("freight_charges") or 0)
            _gst = data.get("gst_pct")
            gst_pct = float(_gst if _gst is not None else 18)
            packing_amt = subtotal * (packing_pct / 100)
            assessable = subtotal + packing_amt + freight
            gst_amt = assessable * (gst_pct / 100)
            grand_total = assessable + gst_amt

            rows.append(["", "Sub-Total", "", "", "", f"{sym} {subtotal:,.2f}"])
            if packing_pct > 0:
                rows.append(["", f"Packing Charges ({packing_pct:.0f}%)", "", "", "", f"{sym} {packing_amt:,.2f}"])
            if freight > 0:
                rows.append(["", "Freight Charges", "", "", "", f"{sym} {freight:,.2f}"])
            if packing_pct > 0 or freight > 0:
                rows.append(["", "Assessable Value", "", "", "", f"{sym} {assessable:,.2f}"])
            if gst_pct > 0:
                rows.append(["", f"IGST ({gst_pct:.0f}%)", "", "", "", f"{sym} {gst_amt:,.2f}"])
            rows.append(["", "GRAND TOTAL", "", "", "", f"{sym} {grand_total:,.2f}"])
            total_row = len(rows) - 1

        col_widths = [0.5 * inch, 4.0 * inch, 0.6 * inch, 0.6 * inch, 1.0 * inch, 1.0 * inch]
        item_tbl = Table(rows, colWidths=col_widths, repeatRows=1)

        if is_tender:
            tbl_style = [
                ("GRID", (0, 0), (-1, -1), 1, colors.darkblue),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("VALIGN", (0, 1), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightblue),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 9),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, 0), 3),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 3),
                ("FONTSIZE", (0, 1), (-1, -1), 9),
                ("ALIGN", (0, 1), (0, -1), "CENTER"),
                ("ALIGN", (1, 1), (1, -1), "LEFT"),
                ("ALIGN", (2, 1), (2, -1), "CENTER"),
                ("ALIGN", (3, 1), (3, -1), "CENTER"),
                ("ALIGN", (4, 1), (4, -1), "CENTER"),
                ("ALIGN", (5, 1), (5, -1), "CENTER"),
                ("TOPPADDING", (0, 1), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 2),
            ]
        else:
            tbl_style = [
                ("GRID", (0, 0), (-1, -1), 1, colors.darkblue),
                ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
                ("VALIGN", (0, 1), (-1, breakdown_start - 1), "TOP"),
                # Header row
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightblue),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 9),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, 0), 3),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 3),
                # Product rows
                ("FONTSIZE", (0, 1), (-1, breakdown_start - 1), 9),
                ("ALIGN", (0, 1), (0, breakdown_start - 1), "CENTER"),
                ("ALIGN", (1, 1), (1, breakdown_start - 1), "LEFT"),
                ("ALIGN", (2, 1), (2, breakdown_start - 1), "CENTER"),
                ("ALIGN", (3, 1), (3, breakdown_start - 1), "CENTER"),
                ("ALIGN", (4, 1), (4, breakdown_start - 1), "RIGHT"),
                ("ALIGN", (5, 1), (5, breakdown_start - 1), "RIGHT"),
                ("TOPPADDING", (0, 1), (-1, breakdown_start - 1), 2),
                ("BOTTOMPADDING", (0, 1), (-1, breakdown_start - 1), 2),
                # Breakdown rows
                ("FONTSIZE", (0, breakdown_start), (-1, -1), 9),
                ("FONTNAME", (1, breakdown_start), (1, -1), "Helvetica-Bold"),
                ("ALIGN", (1, breakdown_start), (1, -1), "CENTER"),
                ("ALIGN", (5, breakdown_start), (5, -1), "RIGHT"),
                ("TOPPADDING", (0, breakdown_start), (-1, -1), 2),
                ("BOTTOMPADDING", (0, breakdown_start), (-1, -1), 2),
                # Grand Total row
                ("BACKGROUND", (0, total_row), (-1, total_row), colors.darkblue),
                ("TEXTCOLOR", (0, total_row), (-1, total_row), colors.white),
                ("FONTNAME", (0, total_row), (-1, total_row), "Helvetica-Bold"),
                ("FONTSIZE", (0, total_row), (-1, total_row), 10),
            ]
            for r in range(breakdown_start, len(rows)):
                tbl_style.append(("SPAN", (1, r), (4, r)))

        item_tbl.setStyle(TableStyle(tbl_style))
        elements.append(item_tbl)
        elements.append(Spacer(1, 8))

        # ── Terms & Conditions ────────────────────────────────────────
        tc = (data.get("terms_conditions") or "").strip()
        terms_rows: list = [["Terms & Conditions", ""]]
        if tc:
            for line in tc.split("\n"):
                if ":" in line:
                    key, val = line.split(":", 1)
                    key, val = key.strip(), val.strip()
                    if key == "Currency":
                        continue
                    if key == "Freight Charges":
                        try:
                            if float(val.replace("Rs. ", "").replace("$ ", "").replace(",", "")) == 0:
                                continue
                        except (ValueError, TypeError):
                            pass
                    if key == "GST Extra":
                        try:
                            if float(val.replace("%", "").strip()) == 0:
                                is_inr = currency.upper() in ("INR", "RS", "RS.")
                                val = "Inclusive" if is_inr else "Not Applicable"
                        except (ValueError, TypeError):
                            pass
                    terms_rows.append([key, val])
        else:
            if gst_pct == 0:
                is_inr = currency.upper() in ("INR", "RS", "RS.")
                _gst_label = "Inclusive" if is_inr else "Not Applicable"
            else:
                _gst_label = f"{gst_pct:.0f}%"
            terms_rows += [
                ["Rates Quoted above are", "Ex-works / FOR Destination"],
                ["Packing Charges", "3% Extra / Nil"],
                ["GST Extra", _gst_label],
                ["Transportation", "Extra to be paid by Buyer"],
                ["Delivery", str(data.get("valid_until") or "As per mutual agreement")],
                ["Payment", "As per mutual agreement"],
                ["Manufactured by and Brand", "E-SAFE"],
                ["Our GST No.", "08AACFE4028Q1Z5"],
            ]

        notes_text = (data.get("notes") or "").strip()
        if notes_text:
            terms_rows.append(["Notes", notes_text])

        terms_label_st = ParagraphStyle("TL", fontSize=9, fontName="Helvetica-Bold", alignment=TA_LEFT)
        terms_val_st = ParagraphStyle("TV", fontSize=9, fontName="Helvetica", alignment=TA_LEFT)
        proc_terms: list = []
        for idx, row in enumerate(terms_rows):
            if idx == 0:
                proc_terms.append(row)
            else:
                proc_terms.append([
                    Paragraph(escape(str(row[0])), terms_label_st),
                    Paragraph(escape(str(row[1])), terms_val_st),
                ])

        terms_tbl = Table(proc_terms, colWidths=[2.8 * inch, 3.5 * inch])
        alt_rows = len(proc_terms)
        t_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightblue),
            ("ALIGN", (0, 0), (-1, 0), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 12),
            ("SPAN", (0, 0), (-1, 0)),
            ("TOPPADDING", (0, 0), (-1, 0), 8),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 12),
            ("GRID", (0, 0), (-1, -1), 1, colors.darkblue),
            ("VALIGN", (0, 1), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 1), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 3),
        ]
        for r in range(2, alt_rows, 2):
            t_style.append(("BACKGROUND", (0, r), (-1, r), colors.lightgrey))
        terms_tbl.setStyle(TableStyle(t_style))
        elements.append(terms_tbl)
        elements.append(Spacer(1, 8))

        # ── Closing ───────────────────────────────────────────────────
        elements.append(Paragraph("Thanking you,", normal_st))
        elements.append(Spacer(1, 8))
        elements.append(Paragraph("For E-Safe Enterprises", normal_st))
        elements.append(Spacer(1, 8))
        elements.append(Paragraph("Authorized Signatory", normal_st))

        pdf.build(elements)
        buffer.seek(0)
        logger.info("Generated offer PDF: %s", data.get("offer_number"))
        return buffer

    # ------------------------------------------------------------------
    # Public: Proforma Invoice PDF  (E-Safe format)
    # ------------------------------------------------------------------

    def generate_proforma_invoice_pdf(
        self, offer: dict[str, Any], pi_data: dict[str, Any]
    ) -> io.BytesIO:
        """Generate a Proforma Invoice PDF for an accepted offer."""
        from datetime import date as _date, datetime as _dt
        from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
        from reportlab.lib.pagesizes import A4

        def _fmt_dmy(raw: Any) -> str:
            if not raw:
                return ""
            if hasattr(raw, "strftime"):
                return raw.strftime("%d/%m/%Y")
            if isinstance(raw, str):
                s = raw.strip()[:10]
                for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                    try:
                        return _dt.strptime(s, fmt).strftime("%d/%m/%Y")
                    except ValueError:
                        continue
            return str(raw)

        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=0.5 * inch,
            rightMargin=0.5 * inch,
            topMargin=0.45 * inch,
            bottomMargin=0.4 * inch,
        )
        elements: list = []
        usable_w = pdf.width  # ~7.27 in on A4

        body_st = ParagraphStyle(
            "PIBody", fontSize=9.5, fontName="Helvetica", leading=12.5, spaceAfter=1
        )
        bold_st = ParagraphStyle(
            "PIBold", fontSize=9.5, fontName="Helvetica-Bold", leading=12.5, spaceAfter=1
        )
        tbl_hdr_st = ParagraphStyle(
            "PITblHdr", fontSize=9, fontName="Helvetica-Bold", alignment=TA_CENTER, leading=11
        )
        tbl_cell_st = ParagraphStyle(
            "PITblCell", fontSize=9, fontName="Helvetica", alignment=TA_LEFT, leading=11
        )
        tbl_lbl_st = ParagraphStyle(
            "PITblLbl", fontSize=9, fontName="Helvetica", alignment=TA_LEFT, leading=11
        )
        tbl_lbl_bold_st = ParagraphStyle(
            "PITblLblB", fontSize=9, fontName="Helvetica-Bold", alignment=TA_LEFT, leading=11
        )
        tbl_right_st = ParagraphStyle(
            "PITblR", fontSize=9, fontName="Helvetica", alignment=TA_RIGHT, leading=11
        )
        tbl_right_bold_st = ParagraphStyle(
            "PITblRB", fontSize=9, fontName="Helvetica-Bold", alignment=TA_RIGHT, leading=11
        )
        tbl_center_st = ParagraphStyle(
            "PITblC", fontSize=9, fontName="Helvetica", alignment=TA_CENTER, leading=11
        )

        # ── Letterhead: logo + company block ──────────────────────────────
        resolved = os.path.realpath(self.logo_path)
        company_info_html = (
            "<font size=13><b>E-SAFE ENTERPRISES</b></font><br/>"
            "G-176 Boranada Industrial Park, JODHPUR-342012 (RAJ.)<br/>"
            "PHONE: +91291 2944321  MOBILE: +91 94133 24321<br/>"
            "email: <u>esafe@esafe.co.in</u>  VISIT US: <u>www.esafe.co.in</u><br/>"
            "<b>GSTN NO 08AACFE4028Q1Z5</b>"
        )
        ci_right_st = ParagraphStyle(
            "PICompany", fontSize=9, fontName="Helvetica", alignment=TA_RIGHT, leading=12
        )
        if os.path.isfile(resolved):
            logo_cell: Any = Image(resolved, width=1.8 * inch, height=0.75 * inch)
            hdr_tbl = Table(
                [[logo_cell, Paragraph(company_info_html, ci_right_st)]],
                colWidths=[2.1 * inch, usable_w - 2.1 * inch],
            )
            hdr_tbl.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
        else:
            hdr_tbl = Table(
                [[Paragraph(company_info_html, ci_right_st)]],
                colWidths=[usable_w],
            )
            hdr_tbl.setStyle(TableStyle([
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]))
        elements.append(hdr_tbl)

        rule_tbl = Table([[""]], colWidths=[usable_w])
        rule_tbl.setStyle(TableStyle([
            ("LINEABOVE", (0, 0), (-1, -1), 1.2, colors.black),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        elements.append(rule_tbl)
        elements.append(Spacer(1, 10))

        # ── PI Number & Date ──────────────────────────────────────────────
        pi_number = str(pi_data.get("pi_number") or "").strip() or f"PI-{offer.get('id', '')}"
        pi_date_str = _fmt_dmy(pi_data.get("pi_date") or _date.today())
        meta_tbl = Table(
            [[
                Paragraph(f"<b>{escape(pi_number)}</b>", body_st),
                Paragraph(f"<b>Dated: {escape(pi_date_str)}</b>", body_st),
            ]],
            colWidths=[2.6 * inch, usable_w - 2.6 * inch],
        )
        meta_tbl.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        elements.append(meta_tbl)
        elements.append(Spacer(1, 8))

        # ── Recipient ("To,") ─────────────────────────────────────────────
        elements.append(Paragraph("To,", body_st))
        cname = str(offer.get("company_name") or "").strip()
        if cname:
            elements.append(Paragraph(f"<b>{escape(cname)}</b>", body_st))
        address = str(offer.get("company_address") or "")
        for ln in [x.strip() for x in address.split("\n") if x.strip()]:
            elements.append(Paragraph(escape(ln), body_st))
        gstin = str(offer.get("company_gstin") or "").strip()
        if gstin:
            elements.append(Paragraph(f"GSTN No: {escape(gstin)}", body_st))
        elements.append(Spacer(1, 8))

        # ── Subject ───────────────────────────────────────────────────────
        po_number = str(pi_data.get("po_number") or "").strip()
        po_date_str = _fmt_dmy(pi_data.get("po_date"))
        if po_number:
            subj = f"<b>Subject: Performa Invoice as {escape(po_number)}</b>"
            if po_date_str:
                subj += f"&nbsp;&nbsp;&nbsp;<b>Dated {escape(po_date_str)}</b>"
        else:
            subj = "<b>Subject: Performa Invoice</b>"
        elements.append(Paragraph(subj, body_st))
        elements.append(Spacer(1, 8))

        # ── Salutation & intro ────────────────────────────────────────────
        elements.append(Paragraph("Dear Sir,", body_st))
        elements.append(Paragraph(
            "We thank you for showing confidence in E-SAFE range of Products and issuing valued Purchase order.",
            body_st,
        ))
        elements.append(Paragraph(
            "As required, please find attached herewith Performa Invoice for your kind reference and necessary action:",
            body_st,
        ))
        elements.append(Spacer(1, 6))

        # ── Currency formatting ───────────────────────────────────────────
        currency = str(offer.get("currency") or "INR").upper()
        _sym_map = {"INR": "", "RS": "", "RS.": "", "USD": "$", "$": "$", "EUR": "€", "€": "€"}
        sym = _sym_map.get(currency, currency + " " if currency else "")

        def _fmt_amt(val: float) -> str:
            return f"{sym}{val:,.2f}"

        # ── Items & Summary Table ─────────────────────────────────────────
        items = offer.get("items") or []
        rate_hdr = f"Rate / Unit{f' ({sym.strip()})' if sym else ''}"
        amt_hdr = f"Total Amount{f' ({sym.strip()})' if sym else ''}"
        rows: list = [[
            Paragraph("S. No.", tbl_hdr_st),
            Paragraph("Item", tbl_hdr_st),
            Paragraph("Qty", tbl_hdr_st),
            Paragraph("Unit", tbl_hdr_st),
            Paragraph(rate_hdr, tbl_hdr_st),
            Paragraph(amt_hdr, tbl_hdr_st),
        ]]

        for idx, item in enumerate(items, 1):
            qty = int(item.get("quantity") or 1)
            up = float(item.get("unit_price") or 0)
            tp = float(item.get("total_price") if item.get("total_price") is not None else qty * up)
            unit_label = str(item.get("unit") or "No.").strip()
            item_desc = resolve_pi_item_description(item)
            rows.append([
                Paragraph(f"{idx:02d}", tbl_center_st),
                Paragraph(escape(item_desc), tbl_cell_st),
                Paragraph(str(qty), tbl_center_st),
                Paragraph(escape(unit_label), tbl_center_st),
                Paragraph(_fmt_amt(up), tbl_right_st),
                Paragraph(_fmt_amt(tp), tbl_right_st),
            ])

        item_end_row = len(rows) - 1

        totals = compute_pi_totals(offer, items)
        subtotal = totals["subtotal"]
        packing_pct = totals["packing_pct"]
        packing_amt = totals["packing_amt"]
        freight = totals["freight"]
        assessable = totals["assessable"]
        gst_pct = totals["gst_pct"]
        gst_amt = totals["gst_amt"]
        round_off = totals["round_off"]
        grand_total = totals["grand_total"]

        # Detect transportation terms from offer's terms_conditions
        tc_raw = str(offer.get("terms_conditions") or "")
        transport_paid_by_esafe = False
        for tc_line in tc_raw.split("\n"):
            if tc_line.lower().startswith("transportation:"):
                if "e-safe" in tc_line.lower() or "esafe" in tc_line.lower():
                    transport_paid_by_esafe = True
                break

        summary_rows_data: list[tuple[str, str, bool]] = [
            ("TOTAL BASIC VALUE", _fmt_amt(subtotal), False),
        ]
        if packing_pct > 0:
            summary_rows_data.append(
                (f"ADD PACKING {packing_pct:g}% extra", _fmt_amt(packing_amt), False)
            )
        if freight > 0:
            summary_rows_data.append(
                ("ADD FREIGHT / TRANSPORTATION CHARGES", _fmt_amt(freight), False)
            )
        elif transport_paid_by_esafe:
            summary_rows_data.append(("TRANSPORTATION", "Included", False))
        else:
            summary_rows_data.append(
                ("ADD TRANSPORTATION EXTRA AT ACTUAL ON TO PAY BASIS", "Extra to Your Account", False)
            )
        summary_rows_data.append(("TOTAL ASSESSABLE VALUE", _fmt_amt(assessable), False))
        if gst_pct > 0:
            summary_rows_data.append((f"ADD GST @ {gst_pct:g}% EXTRA", _fmt_amt(gst_amt), False))
        else:
            gst_note = "Inclusive" if currency in ("INR", "RS", "RS.") else "Not Applicable"
            summary_rows_data.append(("GST", gst_note, False))

        total_label = (
            f"TOTAL INVOICE VALUE (Round Off: +{_fmt_amt(round_off)})"
            if round_off > 0
            else "TOTAL INVOICE VALUE"
        )
        summary_rows_data.append((total_label, _fmt_amt(grand_total), True))

        summary_start = len(rows)
        for lbl, val, is_total in summary_rows_data:
            l_st = tbl_lbl_bold_st if is_total else tbl_lbl_st
            r_st = tbl_right_bold_st if is_total else (
                tbl_center_st if val in ("Extra to Your Account", "Included", "Inclusive", "Not Applicable") else tbl_right_st
            )
            rows.append([
                Paragraph(escape(lbl), l_st),
                "",
                "",
                "",
                "",
                Paragraph(escape(val), r_st),
            ])

        col_widths = [
            0.50 * inch,
            usable_w - (0.50 + 0.50 + 0.55 + 0.95 + 1.15) * inch,
            0.50 * inch,
            0.55 * inch,
            0.95 * inch,
            1.15 * inch,
        ]
        pi_tbl = Table(rows, colWidths=col_widths, repeatRows=1)
        tbl_style: list = [
            ("GRID", (0, 0), (-1, -1), 0.75, colors.black),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F2F4F7")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]
        if item_end_row >= 1:
            tbl_style.append(("VALIGN", (0, 1), (-1, item_end_row), "TOP"))
        for r in range(summary_start, len(rows)):
            tbl_style.append(("SPAN", (0, r), (4, r)))
        tbl_style.append(("BACKGROUND", (0, len(rows) - 1), (-1, len(rows) - 1), colors.HexColor("#F2F4F7")))

        pi_tbl.setStyle(TableStyle(tbl_style))
        elements.append(pi_tbl)
        elements.append(Spacer(1, 8))

        # ── Important Note & Bank Details ─────────────────────────────────
        elements.append(Paragraph("<u><b>Important Note:</b></u>", body_st))
        payment_terms = str(pi_data.get("payment_terms") or "").strip()
        if payment_terms:
            elements.append(Paragraph(f"&nbsp;&nbsp;&nbsp;&nbsp;<b>{escape(payment_terms)}</b>", body_st))

        note_idx = 1
        dispatch_str = _fmt_dmy(pi_data.get("dispatch_date"))
        if dispatch_str:
            elements.append(
                Paragraph(
                    f"&nbsp;&nbsp;&nbsp;{note_idx}.&nbsp;&nbsp;<b><u>Dispatch Date from Jodhpur: {escape(dispatch_str)}</u></b>",
                    body_st,
                )
            )
            note_idx += 1

        elements.append(Paragraph(f"&nbsp;&nbsp;&nbsp;{note_idx}.&nbsp;&nbsp;Our Bank Details:", body_st))
        bank_lines = [
            "a.&nbsp;&nbsp;NAME: <b>HDFC Bank Ltd Plot No 106 Balaji Nagar Basni Silawantan Boranada Jodhpur RAJASTHAN - 342012</b>",
            "b.&nbsp;&nbsp;CURRENT ACCOUNT NO.: <b>99999413324321</b>",
            "c.&nbsp;&nbsp;NEFT/RTGS IFSC CODE: <b>HDFC0003652</b>",
            "d.&nbsp;&nbsp;MICR CODE: <b>342240101</b>",
            "e.&nbsp;&nbsp;Payment Intimation email: <u>esafe@esafe.co.in</u> &nbsp;Mobile: <b>9413324321</b>",
        ]
        bank_st = ParagraphStyle(
            "PIBank", fontSize=9, fontName="Helvetica", leftIndent=28, leading=12, spaceAfter=1
        )
        for bl in bank_lines:
            elements.append(Paragraph(bl, bank_st))

        elements.append(Spacer(1, 10))

        # ── Closing & Signatory ───────────────────────────────────────────
        elements.append(Paragraph("<b>Thanking You</b>", body_st))
        elements.append(Paragraph("<b>For E-Safe Enterprises</b>", body_st))
        elements.append(Spacer(1, 28))
        elements.append(Paragraph("<b>(Authorized Signatory)</b>", body_st))

        elements.append(Spacer(1, 16))
        footer_st = ParagraphStyle(
            "PIFooter", fontSize=8.5, fontName="Helvetica", alignment=TA_CENTER, leading=11, textColor=colors.HexColor("#333333")
        )
        elements.append(Paragraph(
            "<b>- MANUFACTURER -</b><br/>"
            "FIBRE GLASS LADDERS - ELECTRICAL OPERATING &amp; DISCHARGE RODS –<br/>"
            "FIBRE GLASS SCAFFOLD, PLASTIC INJECTION MOULDED PRODUCTS",
            footer_st,
        ))

        pdf.build(elements)
        buffer.seek(0)
        logger.info("Generated Proforma Invoice PDF: %s (offer %s)", pi_number, offer.get("offer_number"))
        return buffer

    # ------------------------------------------------------------------
    # Public: BOQ PDF
    # ------------------------------------------------------------------

    def generate_boq_pdf(self, product: dict[str, Any], boq_lines: list[dict[str, Any]]) -> io.BytesIO:
        """Generate a polished Bill of Quantities PDF for a product."""
        from datetime import date as _date

        DARK_BLUE = colors.HexColor("#1E3A5F")
        LIGHT_BLUE = colors.HexColor("#EAF0F8")
        MID_GREY = colors.HexColor("#F5F5F5")

        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            leftMargin=0.55 * inch,
            rightMargin=0.55 * inch,
            topMargin=0.5 * inch,
            bottomMargin=0.5 * inch,
        )
        elements: list = []

        # ── Logo + Title header ──────────────────────────────────────
        logo_cell: Any
        try:
            logo_cell = Image(self.logo_path, width=90, height=45)
        except Exception:
            logo_cell = Paragraph("<b>E-SAFE</b>", self.title_style)

        title_st = ParagraphStyle("BOQTitle", fontSize=18, fontName="Helvetica-Bold",
                                   textColor=DARK_BLUE, alignment=2, leading=22)
        sub_st = ParagraphStyle("BOQSub", fontSize=9, fontName="Helvetica",
                                 textColor=colors.HexColor("#555555"), alignment=2)
        title_cell = [
            Paragraph("BILL OF QUANTITIES", title_st),
            Paragraph("E-Safe Enterprises  |  G-176 Boranada Industrial Area, Jodhpur 342012", sub_st),
            Paragraph("+91-9773313466  |  accounts@esafe.co.in  |  GSTIN: 08AACFE4028Q1Z5", sub_st),
        ]
        hdr_tbl = Table([[logo_cell, title_cell]], colWidths=[100, None])
        hdr_tbl.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (0, 0), "LEFT"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(hdr_tbl)

        # Blue rule
        rule_tbl = Table([[""]], colWidths=[pdf.width])
        rule_tbl.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, -1), 2, DARK_BLUE)]))
        elements.append(rule_tbl)
        elements.append(Spacer(1, 8))

        # ── Product info box ─────────────────────────────────────────
        lbl_st = ParagraphStyle("Lbl", fontSize=8, fontName="Helvetica-Bold",
                                 textColor=colors.HexColor("#555555"))
        val_st = ParagraphStyle("Val", fontSize=10, fontName="Helvetica-Bold",
                                 textColor=DARK_BLUE)
        val_normal_st = ParagraphStyle("ValN", fontSize=9, fontName="Helvetica",
                                        textColor=colors.black)

        name = str(product.get("name") or "—")
        code = str(product.get("product_code") or "—")
        category = str(product.get("category") or "—")
        description = str(product.get("description") or "")
        unit_price = product.get("default_unit_price")
        price_str = f"₹ {float(unit_price):,.2f}" if unit_price else "—"
        generated_on = _date.today().strftime("%d %b %Y")

        info_data = [
            [
                [Paragraph("PRODUCT NAME", lbl_st), Paragraph(escape(name), val_st)],
                [Paragraph("PRODUCT CODE", lbl_st), Paragraph(escape(code), val_normal_st)],
                [Paragraph("CATEGORY", lbl_st), Paragraph(escape(category), val_normal_st)],
            ],
            [
                [Paragraph("UNIT PRICE", lbl_st), Paragraph(price_str, val_normal_st)],
                [Paragraph("LINES", lbl_st), Paragraph(str(len(boq_lines)), val_normal_st)],
                [Paragraph("GENERATED ON", lbl_st), Paragraph(generated_on, val_normal_st)],
            ],
        ]

        def _info_cell(parts: list) -> Table:
            t = Table([[p] for p in parts], colWidths=[None])
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), LIGHT_BLUE),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (0, 0), 6),
                ("BOTTOMPADDING", (0, -1), (-1, -1), 6),
                ("TOPPADDING", (0, 1), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -2), 1),
            ]))
            return t

        col_w = pdf.width / 3 - 4
        row1 = [_info_cell(parts) for parts in info_data[0]]
        row2 = [_info_cell(parts) for parts in info_data[1]]
        info_grid = Table([row1, row2], colWidths=[col_w, col_w, col_w],
                           rowHeights=None)
        info_grid.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(info_grid)

        # Description block (if present)
        if description:
            elements.append(Spacer(1, 6))
            desc_data = [
                [Paragraph("DESCRIPTION", lbl_st)],
                [Paragraph(escape(description), val_normal_st)],
            ]
            desc_tbl = Table(desc_data, colWidths=[pdf.width])
            desc_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), LIGHT_BLUE),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, 0), 6),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
                ("TOPPADDING", (0, 1), (-1, 1), 2),
                ("BOTTOMPADDING", (0, 1), (-1, 1), 6),
            ]))
            elements.append(desc_tbl)

        elements.append(Spacer(1, 12))

        # ── BOQ materials table ──────────────────────────────────────
        elements.append(Paragraph(
            "<b>Material Requirements</b>",
            ParagraphStyle("SecHdr", fontSize=11, fontName="Helvetica-Bold",
                            textColor=DARK_BLUE, spaceAfter=4),
        ))

        if not boq_lines:
            elements.append(Paragraph("No BOQ lines defined for this product.", self.normal_style))
        else:
            col_h_st = ParagraphStyle("ColH", fontSize=9, fontName="Helvetica-Bold",
                                       textColor=colors.white, alignment=1)
            tbl_data = [[
                Paragraph("#", col_h_st),
                Paragraph("Material Name", col_h_st),
                Paragraph("Section Size", col_h_st),
                Paragraph("Units", col_h_st),
                Paragraph("Qty per Unit", col_h_st),
                Paragraph("Total Qty Consumed", col_h_st),
            ]]
            total_consumed = 0.0
            for idx, line in enumerate(boq_lines, 1):
                sec = float(line.get("section_size") or 0)
                qty = float(line.get("quantity") or 0)
                consumed = float(line.get("total_quantity_consumed") or 0)
                total_consumed += consumed
                sec_str = f"{sec:g}" if sec else "—"
                tbl_data.append([
                    str(idx),
                    Paragraph(escape(str(line.get("name") or "")), self.normal_style),
                    sec_str,
                    str(line.get("units") or "Nos"),
                    f"{qty:g}",
                    f"{consumed:g}",
                ])
            # Totals row
            tbl_data.append([
                "", Paragraph("<b>TOTAL</b>", self.normal_style), "", "", "",
                Paragraph(f"<b>{total_consumed:g}</b>", self.normal_style),
            ])

            cw = [30, None, 80, 60, 80, 110]
            boq_tbl = Table(tbl_data, colWidths=cw, repeatRows=1)

            n = len(tbl_data)
            t_style = [
                # Header
                ("BACKGROUND", (0, 0), (-1, 0), DARK_BLUE),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                # Data
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
                ("LINEBELOW", (0, 0), (-1, 0), 1.5, DARK_BLUE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 1), (0, -1), "CENTER"),
                ("ALIGN", (2, 1), (-1, n - 2), "CENTER"),
                ("LEFTPADDING", (1, 1), (1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                # Alternating rows
                *[("BACKGROUND", (0, r), (-1, r), MID_GREY)
                  for r in range(2, n - 1, 2)],
                # Totals row
                ("BACKGROUND", (0, n - 1), (-1, n - 1), LIGHT_BLUE),
                ("LINEABOVE", (0, n - 1), (-1, n - 1), 1.5, DARK_BLUE),
                ("ALIGN", (5, n - 1), (5, n - 1), "CENTER"),
            ]
            boq_tbl.setStyle(TableStyle(t_style))
            elements.append(boq_tbl)

        # ── Footer ───────────────────────────────────────────────────
        elements.append(Spacer(1, 16))
        footer_st = ParagraphStyle("Footer", fontSize=8, fontName="Helvetica",
                                    textColor=colors.HexColor("#888888"), alignment=1)
        elements.append(Paragraph(
            "E-Safe Enterprises  ·  G-176 Boranada Industrial Area, Jodhpur, Rajasthan 342012  "
            "·  GSTIN: 08AACFE4028Q1Z5",
            footer_st,
        ))

        pdf.build(elements)
        buffer.seek(0)
        logger.info("Generated BOQ PDF: %s", product.get("name"))
        return buffer

    def generate_attendance_pdf(self, grid: dict[str, Any]) -> io.BytesIO:
        """Render a month's attendance sheet: employees down, days across.

        Takes the same structure the attendance grid endpoint returns, so the
        printed sheet and the on-screen one cannot drift apart.
        """
        from datetime import date as _date

        DARK_BLUE = colors.HexColor("#1E3A5F")
        LIGHT_BLUE = colors.HexColor("#EAF0F8")
        SUNDAY_BG = colors.HexColor("#F0E6E6")
        GRID_GREY = colors.HexColor("#BBBBBB")

        days: list[dict] = grid.get("days") or []
        statuses: list[str] = list(grid.get("statuses") or [])
        groups: list[dict] = grid.get("groups") or []
        month_label = str(grid.get("month") or "")
        try:
            y, m = month_label.split("-")
            month_title = _date(int(y), int(m), 1).strftime("%B %Y")
        except Exception:
            month_title = month_label or "—"

        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=landscape(letter),
            leftMargin=0.35 * inch,
            rightMargin=0.35 * inch,
            topMargin=0.4 * inch,
            bottomMargin=0.4 * inch,
            title=f"Attendance {month_title}",
        )
        elements: list = []

        # ── Header ───────────────────────────────────────────────────
        logo_cell: Any
        try:
            logo_cell = Image(self.logo_path, width=90, height=45)
        except Exception:
            logo_cell = Paragraph("<b>E-SAFE</b>", self.title_style)

        title_st = ParagraphStyle("AttTitle", fontSize=16, fontName="Helvetica-Bold",
                                  textColor=DARK_BLUE, alignment=2, leading=20)
        sub_st = ParagraphStyle("AttSub", fontSize=8, fontName="Helvetica",
                                textColor=colors.HexColor("#555555"), alignment=2)
        hdr = Table(
            [[logo_cell, [
                Paragraph(f"ATTENDANCE — {escape(month_title).upper()}", title_st),
                Paragraph("E-Safe Enterprises  |  G-176 Boranada Industrial Area, Jodhpur 342012", sub_st),
                Paragraph(
                    f"{grid.get('employee_count', 0)} employees  |  "
                    f"Generated {_date.today().strftime('%d %b %Y')}", sub_st),
            ]]],
            colWidths=[100, None],
        )
        hdr.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(hdr)
        elements.append(Table([[""]], colWidths=[pdf.width],
                              style=TableStyle([("LINEABOVE", (0, 0), (-1, -1), 2, DARK_BLUE)])))
        elements.append(Spacer(1, 6))

        # ── Column widths: name, one per day, one per status total ───
        n_days, n_stat = len(days), len(statuses)
        total_w = 24.0
        name_w = max(70.0, pdf.width - (n_days * 15.5) - (n_stat * total_w))
        day_w = (pdf.width - name_w - n_stat * total_w) / n_days if n_days else 0
        col_widths = [name_w] + [day_w] * n_days + [total_w] * n_stat

        head_day = [str(d["day"]) for d in days]
        head_wd = [str(d["weekday"])[:1] for d in days]
        data: list[list[Any]] = [
            ["Employee"] + head_day + statuses,
            [""] + head_wd + [""] * n_stat,
        ]

        sunday_cols = [i + 1 for i, d in enumerate(days) if d.get("is_sunday")]
        group_rows: list[int] = []
        style: list[tuple] = [
            ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 1), 6),
            ("BACKGROUND", (0, 0), (-1, 1), LIGHT_BLUE),
            ("TEXTCOLOR", (0, 0), (-1, 1), DARK_BLUE),
            ("GRID", (0, 0), (-1, -1), 0.25, GRID_GREY),
            ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
            ("LEFTPADDING", (1, 0), (-1, -1), 0),
            ("RIGHTPADDING", (1, 0), (-1, -1), 0),
            ("LEFTPADDING", (0, 0), (0, -1), 4),
        ]

        # Names go in a Paragraph so a long one wraps inside its column; as a
        # plain string it overflowed into the first day column.
        name_st = ParagraphStyle("AttName", fontSize=6, fontName="Helvetica",
                                 leading=7, textColor=colors.black)

        for grp in groups:
            employees = grp.get("employees") or []
            if not employees:
                continue
            group_rows.append(len(data))
            data.append([str(grp.get("group") or "—")] + [""] * (n_days + n_stat))
            for emp in employees:
                marks = emp.get("marks") or {}
                totals = emp.get("totals") or {}
                name = escape(str(emp.get("name") or "—"))
                if not emp.get("active", True):
                    name += ' <font color="#888888">(inactive)</font>'
                data.append(
                    [Paragraph(name, name_st)]
                    + [str(marks.get(str(d["day"]), "")) for d in days]
                    + [str(totals.get(s, 0) or "") for s in statuses]
                )

        if not groups:
            data.append(["No employees"] + [""] * (n_days + n_stat))

        for r in group_rows:
            style += [
                ("SPAN", (0, r), (-1, r)),
                ("BACKGROUND", (0, r), (-1, r), DARK_BLUE),
                ("TEXTCOLOR", (0, r), (-1, r), colors.white),
                ("FONTNAME", (0, r), (-1, r), "Helvetica-Bold"),
                ("FONTSIZE", (0, r), (-1, r), 7),
                ("ALIGN", (0, r), (-1, r), "LEFT"),
            ]
        for c in sunday_cols:
            style.append(("BACKGROUND", (c, 2), (c, -1), SUNDAY_BG))
        # Group banners paint over the Sunday tint, so restore them afterwards.
        for r in group_rows:
            style.append(("BACKGROUND", (0, r), (-1, r), DARK_BLUE))

        style += [
            ("FONTSIZE", (0, 2), (-1, -1), 6),
            ("FONTNAME", (0, 2), (0, -1), "Helvetica"),
            ("FONTNAME", (n_days + 1, 2), (-1, -1), "Helvetica-Bold"),
            ("LINEBEFORE", (n_days + 1, 0), (n_days + 1, -1), 1, DARK_BLUE),
        ]

        tbl = Table(data, colWidths=col_widths, repeatRows=2)
        tbl.setStyle(TableStyle(style))
        elements.append(tbl)

        # ── Legend ───────────────────────────────────────────────────
        elements.append(Spacer(1, 6))
        legend_st = ParagraphStyle("AttLegend", fontSize=7, fontName="Helvetica",
                                   textColor=colors.HexColor("#555555"))
        elements.append(Paragraph(
            "P = Present   ·   A = Absent   ·   S = Sunday   ·   H = Holiday   "
            "·   SL = Sick Leave   ·   LW = Leave Without Pay",
            legend_st,
        ))

        def _footer(canvas, doc) -> None:  # noqa: ANN001
            """Drawn per page rather than appended as a flowable.

            As a flowable it could not fit under a full month of rows and
            spilled onto a second, otherwise blank, page.
            """
            canvas.saveState()
            canvas.setFont("Helvetica", 7)
            canvas.setFillColor(colors.HexColor("#888888"))
            canvas.drawCentredString(
                doc.pagesize[0] / 2.0,
                0.22 * inch,
                "E-Safe Enterprises  ·  G-176 Boranada Industrial Area, Jodhpur, Rajasthan 342012"
                "  ·  GSTIN: 08AACFE4028Q1Z5",
            )
            canvas.restoreState()

        pdf.build(elements, onFirstPage=_footer, onLaterPages=_footer)
        buffer.seek(0)
        logger.info("Generated attendance PDF for %s", month_label)
        return buffer
