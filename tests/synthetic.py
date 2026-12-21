"""Synthetic PDF fixtures for offline tests only; small sample has printed folios 41–43."""
def label(x, y, text, size=10):
    return f'BT /F {size} Tf {x} {y} Td ({text}) Tj ET\n'

p1 = label(24, 330, 'Synthetic methods', 14)
p1 += label(24, 292, 'Zircon calibration used exactly 27 synthetic records.')
p1 += label(24, 279, 'The control received no treatment; all labels were fixed.')
p1 += label(24, 20, '41')

p2 = label(24, 330, 'Synthetic measurements', 14)
p2 += label(24, 300, 'Amber counts rose from 2 to 6, then fell to 4.')
p2 += '0.8 w 62 256 m 62 96 l 302 96 l S\n'
for n in range(0, 9, 2):
    y = 96 + n * 20
    p2 += label(46, y - 3, n) + f'57 {y} m 62 {y} l S\n'
for x, category, n in [(102, 'A', 2), (182, 'B', 6), (262, 'C', 4)]:
    p2 += label(x - 3, 78, category) + f'q 0.1 0.4 0.8 rg {x - 18} 96 36 {20*n} re f Q\n'
p2 += label(24, 52, 'Figure 1. Amber counts by group.') + label(24, 20, '42')

p3 = label(24, 330, 'Synthetic comparison', 14)
p3 += label(24, 298, 'Table 1. Cobalt counts by group.')
for x in (60, 180, 300):
    p3 += f'{x} 200 m {x} 284 l S\n'
for y in (200, 228, 256, 284):
    p3 += f'60 {y} m 300 {y} l S\n'
for y, key, val in [(266, 'Group', 'Count'), (238, 'D', '3'), (210, 'E', '7')]:
    p3 += label(80, y, key) + label(200, y, val)
p3 += 'q 160 0 0 80 100 90 cm /Raster Do Q\n'
p3 += label(125, 78, 'D') + label(213, 78, 'E')
p3 += label(24, 52, 'Figure 2. Raster comparison of D and E.')
p3 += label(24, 36, 'Results apply only to synthetic groups.') + label(24, 20, '43')
bitmap = bytes(50 if (5 <= x < 10 and y >= 13) or (27 <= x < 32 and y >= 5) else 255
               for y in range(20) for x in range(40))
assert len(bitmap) == 800 and bitmap.count(50) == 110

def stream(data, props=''):
    return f'<< {props} /Length {len(data)} >>\nstream\n'.encode() + data + b'\nendstream'

def make_pdf(pages, size='360 360'):
    kids = ' '.join(f'{5+2*i} 0 R' for i in range(len(pages)))
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               f'<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>'.encode(),
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
               stream(bitmap, '/Type /XObject /Subtype /Image /Width 40 /Height 20 /BitsPerComponent 8 /ColorSpace /DeviceGray')]
    for i, page in enumerate(pages):
        image = '/XObject << /Raster 4 0 R >>' if '/Raster' in page else ''
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {size}] /Resources << /Font << /F 3 0 R >> {image} >> /Contents {6+2*i} 0 R >>'.encode())
        objects.append(stream(page.encode()))
    pdf = b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'
    count = len(objects) + 1
    xref = f'xref\n0 {count}\n0000000000 65535 f \n'
    for i, obj in enumerate(objects, 1):
        xref += f'{len(pdf):010d} 00000 n \n'
        pdf += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    return pdf + (xref + f'trailer\n<< /Root 1 0 R /Size {count} >>\nstartxref\n{len(pdf)}\n%%EOF\n').encode()


pdf = make_pdf((p1, p2, p3))


def dense_pdf(count=15):
    pages = []
    for n in range(1, count + 1):
        page = label(36, 756, f'Synthetic paper page {n}', 14)
        for i in range(1 if n in (9, 12, 15) else 63):
            page += label(36, 731 - i * 11, f'Sample {n:02d}-{i:02d}. The calibration used synthetic labels only. We compared the resulting scores across both groups.', 9)
        pages.append(page + label(36, 24, f'End of page {n}'))
    return make_pdf(pages, '612 792')
