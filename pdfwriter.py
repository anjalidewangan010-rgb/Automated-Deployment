"""A tiny, dependency-free PDF writer for the one-page résumé.

The PDF is generated from the same YAML that drives the website, so the
downloadable résumé can never drift from the portfolio content.
"""

from __future__ import annotations

import textwrap
from datetime import datetime, timezone
from typing import Any

PAGE_W = 595.28
PAGE_H = 841.89
MARGIN = 50.0
CONTENT_W = PAGE_W - MARGIN * 2

INK = (0.06, 0.07, 0.06)
MUTED = (0.36, 0.38, 0.34)
LIME = (0.72, 0.86, 0.30)
RULE = (0.80, 0.79, 0.75)


def _ascii(text: str) -> str:
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
        "\u00b7": "|",
        "\u2022": "-",
        "\u2192": "->",
        "\u2726": "*",
        "\u00a0": " ",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    return text.encode("latin-1", "replace").decode("latin-1")


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class Page:
    def __init__(self) -> None:
        self.ops: list[str] = []

    def text(
        self,
        x: float,
        y: float,
        value: str,
        *,
        font: str = "F1",
        size: float = 9.0,
        color: tuple[float, float, float] = INK,
    ) -> None:
        value = _ascii(value)
        if not value:
            return
        r, g, b = color
        self.ops.append(
            f"BT /{font} {size:.2f} Tf {r:.3f} {g:.3f} {b:.3f} rg "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm ({_escape(value)}) Tj ET"
        )

    def line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        width: float = 0.6,
        color: tuple[float, float, float] = RULE,
    ) -> None:
        r, g, b = color
        self.ops.append(
            f"{width:.2f} w {r:.3f} {g:.3f} {b:.3f} RG "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S"
        )

    def rect(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        *,
        color: tuple[float, float, float] = LIME,
    ) -> None:
        r, g, b = color
        self.ops.append(f"{r:.3f} {g:.3f} {b:.3f} rg {x:.2f} {y:.2f} {width:.2f} {height:.2f} re f")

    def stream(self) -> str:
        return "\n".join(self.ops)


class Resume:
    def __init__(self, profile: dict[str, Any], build: dict[str, str]) -> None:
        self.profile = profile
        self.build = build
        self.pages: list[Page] = []
        self.page = Page()
        self.pages.append(self.page)
        self.y = PAGE_H - MARGIN

    # ------------------------------------------------------------------
    # Measuring / wrapping
    # ------------------------------------------------------------------
    @staticmethod
    def _wrap(value: str, width: float, size: float, *, bold: bool = False) -> list[str]:
        factor = 0.55 if bold else 0.51
        max_chars = max(12, int(width / (size * factor)))
        return textwrap.wrap(_ascii(value), width=max_chars, break_long_words=False) or [""]

    def _space(self, needed: float, *, section: str = "") -> None:
        if self.y - needed >= MARGIN + 28:
            return
        self.page = Page()
        self.pages.append(self.page)
        self.y = PAGE_H - MARGIN
        header = self.profile["person"]["name"].upper()
        self.page.text(MARGIN, self.y, header, font="F2", size=8, color=MUTED)
        if section:
            self.page.text(PAGE_W - MARGIN - 90, self.y, section.upper(), font="F1", size=7.5, color=MUTED)
        self.page.line(MARGIN, self.y - 8, PAGE_W - MARGIN, self.y - 8, color=RULE)
        self.y -= 30

    def _section(self, title: str) -> None:
        self._space(42, section=title)
        self.y -= 4
        self.page.text(MARGIN, self.y, title.upper(), font="F2", size=8.5, color=INK)
        self.page.line(MARGIN, self.y - 7, PAGE_W - MARGIN, self.y - 7, color=RULE)
        self.y -= 18

    def _paragraph(
        self,
        value: str,
        *,
        size: float = 9,
        color: tuple[float, float, float] = MUTED,
        width: float = CONTENT_W,
        indent: float = 0,
        leading: float = 12.4,
        font: str = "F1",
    ) -> None:
        lines = self._wrap(value, width - indent, size)
        self._space(leading * len(lines) + 4)
        for line in lines:
            self.page.text(MARGIN + indent, self.y, line, font=font, size=size, color=color)
            self.y -= leading

    # ------------------------------------------------------------------
    # Sections
    # ------------------------------------------------------------------
    def header(self) -> None:
        person = self.profile["person"]
        self.page.rect(0, PAGE_H - 12, PAGE_W, 12)
        self.page.text(MARGIN, self.y - 14, person["name"], font="F2", size=26, color=INK)
        self.y -= 42
        self.page.text(MARGIN, self.y, person["role"].upper(), font="F2", size=9.5, color=MUTED)
        self.y -= 18

        contact_bits = [person.get("location", ""), person.get("email", "")]
        for link in person.get("links", []):
            if link.get("label") != "Email":
                contact_bits.append(link.get("url", "").replace("https://", "").replace("http://", ""))
        contact = "   |   ".join(bit for bit in contact_bits if bit)
        self.page.text(MARGIN, self.y, contact, font="F1", size=7.8, color=MUTED)
        self.y -= 16
        self.page.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=1.1, color=INK)
        self.y -= 20

    def summary(self) -> None:
        self._section("Profile")
        self._paragraph(self.profile["person"].get("resume_summary", ""), size=9.1, color=INK, leading=13)
        self.y -= 6

    def skills(self) -> None:
        self._section("Technical Skills")
        label_x = MARGIN
        value_x = MARGIN + 130
        value_width = CONTENT_W - 130
        for group in self.profile.get("skills", []):
            items = ", ".join(group.get("items", []))
            lines = self._wrap(items, value_width, 8.4)
            self._space(13 * len(lines) + 4)
            self.page.text(label_x, self.y, group.get("title", ""), font="F2", size=8.4, color=INK)
            for index, line in enumerate(lines):
                if index:
                    self.y -= 11.6
                self.page.text(value_x, self.y, line, font="F1", size=8.4, color=MUTED)
            self.y -= 13.4
        self.y -= 4

    def experience(self) -> None:
        self._section("Experience")
        for job in self.profile.get("experience", []):
            lines_needed = 28 + len(job.get("bullets", [])) * 13
            self._space(lines_needed)
            self.page.text(MARGIN, self.y, job.get("role", ""), font="F2", size=9.6, color=INK)
            period = _ascii(job.get("period", ""))
            self.page.text(PAGE_W - MARGIN - len(period) * 4.2, self.y, period, font="F1", size=7.8, color=MUTED)
            self.y -= 12.6
            company = f"{job.get('company', '')} - {job.get('location', '')}".strip(" -")
            self.page.text(MARGIN, self.y, company, font="F3", size=8.4, color=MUTED)
            self.y -= 13
            for bullet in job.get("bullets", []):
                lines = self._wrap(bullet, CONTENT_W - 12, 8.3)
                self._space(11.8 * len(lines) + 2)
                self.page.text(MARGIN + 2, self.y, "-", font="F1", size=8.3, color=MUTED)
                for index, line in enumerate(lines):
                    if index:
                        self.y -= 11.5
                    self.page.text(MARGIN + 12, self.y, line, font="F1", size=8.3, color=MUTED)
                self.y -= 11.8
            self.y -= 4

    def projects(self) -> None:
        self._section("Selected Projects")
        for project in self.profile.get("projects", [])[:2]:
            self._space(34)
            self.page.text(MARGIN, self.y, project.get("name", ""), font="F2", size=9.4, color=INK)
            tags = " / ".join(project.get("tags", []))
            self.page.text(PAGE_W - MARGIN - len(tags) * 3.7, self.y, tags, font="F1", size=7.2, color=MUTED)
            self.y -= 12
            self._paragraph(project.get("summary", ""), size=8.4, width=CONTENT_W, leading=11.4)
            self.y -= 5

    def education(self) -> None:
        self._section("Education")
        education = self.profile.get("education", {})
        self._space(40)
        self.page.text(MARGIN, self.y, education.get("degree", ""), font="F2", size=9.4, color=INK)
        period = _ascii(education.get("period", ""))
        self.page.text(PAGE_W - MARGIN - len(period) * 4.2, self.y, period, font="F1", size=7.8, color=MUTED)
        self.y -= 12.5
        self.page.text(MARGIN, self.y, education.get("school", ""), font="F1", size=8.4, color=MUTED)
        self.y -= 11.5
        self.page.text(MARGIN, self.y, education.get("detail", ""), font="F1", size=8.2, color=MUTED)
        self.y -= 14

    def certifications(self) -> None:
        self._section("Certifications")
        certs = self.profile.get("certifications", [])
        for cert in certs:
            self._space(13)
            label = f"{cert.get('name', '')} ({cert.get('code', '')})"
            self.page.text(MARGIN, self.y, label, font="F1", size=8.4, color=MUTED)
            year = _ascii(str(cert.get("year", "")))
            self.page.text(PAGE_W - MARGIN - 18, self.y, year, font="F1", size=7.8, color=MUTED)
            self.y -= 12.4

    def footer(self) -> None:
        total = len(self.pages)
        for index, page in enumerate(self.pages, start=1):
            page.line(MARGIN, MARGIN - 10, PAGE_W - MARGIN, MARGIN - 10, color=RULE)
            page.text(
                MARGIN,
                MARGIN - 24,
                f"Generated by DeployFlow  |  {self.build.get('time', '')}  |  rev {self.build.get('short_sha', 'local')}",
                font="F1",
                size=7,
                color=MUTED,
            )
            page.text(PAGE_W - MARGIN - 30, MARGIN - 24, f"{index} / {total}", font="F1", size=7, color=MUTED)

    def render(self) -> bytes:
        self.header()
        self.summary()
        self.skills()
        self.experience()
        self.projects()
        self.education()
        self.certifications()
        self.footer()

        objects: list[bytes] = []
        # Object numbers are assigned after collection; pages refer forward.
        font_objects = {
            "F1": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            "F2": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
            "F3": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>",
        }

        page_count = len(self.pages)
        # Fixed object layout:
        # 1 catalog, 2 pages, 3-5 fonts, 6 resources, 7 info, then page/content pairs.
        page_numbers = [8 + index * 2 for index in range(page_count)]
        pages_kids = " ".join(f"{number} 0 R" for number in page_numbers)

        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Count {page_count} /Kids [{pages_kids}] >>".encode("latin-1"))
        objects.append(font_objects["F1"])
        objects.append(font_objects["F2"])
        objects.append(font_objects["F3"])
        objects.append(b"<< /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >>")
        info = (
            f"<< /Title ({_escape(_ascii(self.profile['person']['name']))} - Resume) "
            f"/Author ({_escape(_ascii(self.profile['person']['name']))}) "
            f"/Creator (DeployFlow) /Producer (DeployFlow PDF Writer) >>"
        )
        objects.append(info.encode("latin-1"))

        for index, page in enumerate(self.pages):
            content = page.stream().encode("latin-1")
            page_obj_number = 8 + index * 2
            content_obj_number = page_obj_number + 1
            page_obj = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                f"/Resources 6 0 R /Contents {content_obj_number} 0 R >>"
            )
            objects.append(page_obj.encode("latin-1"))
            stream_header = f"<< /Length {len(content)} >>\nstream\n".encode("latin-1")
            objects.append(stream_header + content + b"\nendstream")

        buffer = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = []
        for number, obj in enumerate(objects, start=1):
            offsets.append(len(buffer))
            buffer.extend(f"{number} 0 obj\n".encode("latin-1"))
            buffer.extend(obj)
            buffer.extend(b"\nendobj\n")

        xref_offset = len(buffer)
        buffer.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
        buffer.extend(b"0000000000 65535 f \n")
        for offset in offsets:
            buffer.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
        buffer.extend(
            (
                f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 7 0 R >>\n"
                f"startxref\n{xref_offset}\n%%EOF\n"
            ).encode("latin-1")
        )
        return bytes(buffer)


def build_resume_pdf(profile: dict[str, Any], build: dict[str, str]) -> bytes:
    return Resume(profile, build).render()
