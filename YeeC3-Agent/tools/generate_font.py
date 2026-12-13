"""Build a private, local OLED font from an installed typeface. Do not redistribute the output."""
import argparse
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

def glyph(font, char):
    img = Image.new("L", (16, 16))
    canvas = ImageDraw.Draw(img)
    x1, y1, x2, y2 = canvas.textbbox((0, 0), char, font=font)
    canvas.text(((16-x1-x2)//2, (16-y1-y2)//2), char, font=font, fill=255)
    return [sum((img.getpixel((x, y+b)) >= 96) << b for b in range(8))
            for y in (0, 8) for x in range(16)]

def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--font", type=Path, default=Path(r"C:\Windows\Fonts\msyh.ttc"))
    opt = cli.parse_args()
    if not opt.font.is_file():
        cli.error("Pass --font with a locally licensed Chinese TTF/TTC")
    face = ImageFont.truetype(str(opt.font), 15)
    chars = set(chr(i) for i in range(32, 127))
    chars.update("℃°…—“”‘’·")
    for high in range(0xa1, 0xf8):
        for low in range(0xa1, 0xff):
            chars.update(bytes((high, low)).decode("gb2312", errors="ignore"))
    output = Path(__file__).resolve().parents[1]/"components/ui/generated/font.inc"
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp=output.with_suffix(".tmp")
    with tmp.open("w",encoding="ascii",newline="\n") as f:
        f.write("static constexpr Glyph font_table[] = {\n")
        for ch in sorted(chars):
            f.write("{%d,{" % ord(ch) + ",".join(map(str,glyph(face,ch)))+"}},\n")
        f.write("};\n")
    tmp.replace(output)
    print(f"{len(chars)} glyphs, {len(chars)*34} bytes, {output}")

if __name__=="__main__":
    main()
