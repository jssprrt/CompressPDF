#!/usr/bin/env python3
"""
PDF Compression Tool
Compresses large PDFs with configurable quality levels.

Strategy (in order):
  1. Ghostscript  — best compression, preserves text/vectors
  2. qpdf repair → Ghostscript retry  — for structurally damaged PDFs
  3. pypdf + Pillow  — re-compress embedded images in-place
  4. pdftoppm → JPEG → PDF  — last resort rasterization for unreadable PDFs
                               (loses text selectability, but always works)
"""

import argparse
import glob
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


GS_PRESETS = {
    "screen":   {"desc": "Screen-res  (72 dpi)  — smallest file, lowest quality",     "setting": "/screen",   "dpi": 72,  "quality": 40},
    "ebook":    {"desc": "eBook      (150 dpi)  — good balance for digital reading",  "setting": "/ebook",    "dpi": 150, "quality": 60},
    "printer":  {"desc": "Print      (300 dpi)  — high quality, moderate compression","setting": "/printer",  "dpi": 300, "quality": 80},
    "prepress": {"desc": "Prepress   (300 dpi+) — maximum quality, least compression","setting": "/prepress", "dpi": 300, "quality": 90},
}

DEFAULT_PRESET = "ebook"
MIN_PLAUSIBLE_RATIO = 0.001  


def file_size_mb(path):
    return os.path.getsize(path) / (1024 * 1024)


def run(cmd, timeout=900):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr


def plausible(input_path, output_path):
    """Return True if output_path has a sane size relative to input_path."""
    in_sz = os.path.getsize(input_path)
    out_sz = os.path.getsize(output_path)
    return out_sz > max(4096, in_sz * MIN_PLAUSIBLE_RATIO)


def repair_with_qpdf(input_path, output_path):
    if not shutil.which("qpdf"):
        return False
    code, _, _ = run(["qpdf", input_path, output_path])
    return code == 0 and os.path.getsize(output_path) > 4096


def compress_with_ghostscript(input_path, output_path, preset):
    if not shutil.which("gs"):
        return False
    cmd = [
        "gs",
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.5",
        f"-dPDFSETTINGS={GS_PRESETS[preset]['setting']}",
        "-dNOPAUSE", "-dQUIET", "-dBATCH",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        f"-sOutputFile={output_path}",
        input_path,
    ]
    try:
        code, _, _ = run(cmd, timeout=900)
        return code == 0 and plausible(input_path, output_path)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def compress_with_pypdf(input_path, output_path, quality):
    try:
        from pypdf import PdfReader, PdfWriter
        from PIL import Image

        reader = PdfReader(input_path)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)

        for page in writer.pages:
            for img_obj in page.images:
                try:
                    img = Image.open(io.BytesIO(img_obj.data))
                    if img.mode in ("RGBA", "P"):
                        img = img.convert("RGB")
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=quality, optimize=True)
                    img_obj.replace(buf.getvalue())
                except Exception:
                    pass
            page.compress_content_streams()

        with open(output_path, "wb") as f:
            writer.write(f)

        return plausible(input_path, output_path)
    except Exception as e:
        print(f"  [pypdf] {e}", file=sys.stderr)
        return False


def compress_rasterize(input_path, output_path, preset, tmpdir):

    if not shutil.which("pdftoppm"):
        return False

    dpi = GS_PRESETS[preset]["dpi"]
    quality = GS_PRESETS[preset]["quality"]
    img_prefix = os.path.join(tmpdir, "pg")

    code, _, err = run(
        ["pdftoppm", "-r", str(dpi), "-jpeg", "-jpegopt", f"quality={quality}",
         input_path, img_prefix],
        timeout=600,
    )
    if code != 0:
        print(f"  [pdftoppm] {err.strip()}", file=sys.stderr)
        return False

    pages = sorted(glob.glob(f"{img_prefix}-*.jpg"))
    if not pages:
        return False

    try:
        from PIL import Image
        from reportlab.lib.pagesizes import landscape
        from reportlab.pdfgen import canvas

        # Build PDF page by page using reportlab
        c = None
        for i, jpg in enumerate(pages):
            img = Image.open(jpg)
            w_px, h_px = img.size
            # Convert pixels → points (72 pt/inch)
            w_pt = w_px * 72.0 / dpi
            h_pt = h_px * 72.0 / dpi

            if i == 0:
                c = canvas.Canvas(output_path, pagesize=(w_pt, h_pt))

            c.setPageSize((w_pt, h_pt))
            c.drawImage(jpg, 0, 0, width=w_pt, height=h_pt)
            c.showPage()

        if c:
            c.save()
            return plausible(input_path, output_path)
        return False

    except ImportError:
        # reportlab not available — try Pillow-only approach (single-page or multi-page TIFF)
        try:
            from PIL import Image
            imgs = [Image.open(p).convert("RGB") for p in pages]
            imgs[0].save(
                output_path,
                save_all=True,
                append_images=imgs[1:],
                format="PDF",
                resolution=dpi,
                quality=quality,
            )
            return plausible(input_path, output_path)
        except Exception as e2:
            print(f"  [rasterize] {e2}", file=sys.stderr)
            return False


def compress(input_path, output_path, preset, force_fallback):
    input_path = os.path.abspath(input_path)

    if not os.path.isfile(input_path):
        print(f"Error: file not found — {input_path}", file=sys.stderr)
        sys.exit(1)

    if output_path is None:
        p = Path(input_path)
        output_path = str(p.parent / f"{p.stem}_compressed{p.suffix}")

    input_size = file_size_mb(input_path)
    print(f"  Input : {input_path}")
    print(f"  Size  : {input_size:.2f} MB")
    print(f"  Preset: {preset} — {GS_PRESETS[preset]['desc']}")
    print(f"  Output: {output_path}")
    print()

    work_input = input_path

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_out = os.path.join(tmpdir, "compressed.pdf")
        success = False
        method_used = ""
        repaired = False

        if not force_fallback:
            print("Compressing with Ghostscript...", end=" ", flush=True)
            if compress_with_ghostscript(work_input, tmp_out, preset):
                success = True
                method_used = "Ghostscript"
                print("done.")
            else:
                print("failed.")

                if shutil.which("qpdf"):
                    tmp_repaired = os.path.join(tmpdir, "repaired.pdf")
                    print("Repairing PDF with qpdf...", end=" ", flush=True)
                    if repair_with_qpdf(work_input, tmp_repaired):
                        print("done. Retrying Ghostscript...", end=" ", flush=True)
                        work_input = tmp_repaired
                        repaired = True
                        if compress_with_ghostscript(work_input, tmp_out, preset):
                            success = True
                            method_used = "qpdf repair + Ghostscript"
                            print("done.")
                        else:
                            print("failed.")
                    else:
                        print("failed.")

        skip_pypdf = repaired and input_size > 50
        if not success and not skip_pypdf:
            print("Trying pypdf + Pillow...", end=" ", flush=True)
            if compress_with_pypdf(work_input, tmp_out, GS_PRESETS[preset]["quality"]):
                success = True
                method_used = "pypdf + Pillow" + (" (after qpdf repair)" if repaired else "")
                print("done.")
            else:
                print("failed.")
        elif not success and skip_pypdf:
            print("Skipping pypdf (large damaged PDF — rasterization will be faster).")

        # ── Method 3: pdftoppm rasterization ────────────────────────────────
        if not success:
            print(f"Rasterizing via pdftoppm ({GS_PRESETS[preset]['dpi']} dpi)...", end=" ", flush=True)
            if compress_rasterize(work_input, tmp_out, preset, tmpdir):
                success = True
                method_used = f"rasterized ({GS_PRESETS[preset]['dpi']} dpi JPEG)"
                print("done.")
                print("  Note: text is no longer selectable in the rasterized output.")
            else:
                print("failed.")

        if not success:
            print("\nAll methods failed. The PDF may be encrypted or severely corrupt.", file=sys.stderr)
            sys.exit(1)

        output_size = file_size_mb(tmp_out)
        reduction_pct = (1 - output_size / input_size) * 100

        if output_size >= input_size and "rasterized" not in method_used:
            print(f"\nNote: output ({output_size:.2f} MB) is not smaller than input.")
            print("This PDF may already be well-optimized.\n")

        shutil.move(tmp_out, output_path)

    print("=" * 56)
    print(f"  Method      : {method_used}")
    print(f"  Input size  : {input_size:.2f} MB")
    print(f"  Output size : {output_size:.2f} MB")
    print(f"  Reduction   : {reduction_pct:+.1f}%")
    print(f"  Saved to    : {output_path}")
    print("=" * 56)

def main():
    parser = argparse.ArgumentParser(
        description="Compress a PDF file with configurable quality presets.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n".join(
            ["Quality presets:"]
            + [f"  {k:10s} — {v['desc']}" for k, v in GS_PRESETS.items()]
            + [f"\nDefault preset: {DEFAULT_PRESET}"]
        ),
    )
    parser.add_argument("input", help="Path to the input PDF file")
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="Output path (default: <input>_compressed.pdf)",
    )
    parser.add_argument(
        "-q", "--quality",
        choices=list(GS_PRESETS.keys()),
        default=DEFAULT_PRESET,
        metavar="PRESET",
        help=f"Quality preset: {', '.join(GS_PRESETS.keys())} (default: {DEFAULT_PRESET})",
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="Skip Ghostscript; use pypdf+Pillow directly",
    )

    args = parser.parse_args()
    compress(args.input, args.output, args.quality, args.fallback)


if __name__ == "__main__":
    main()
