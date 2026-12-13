"""Read the historical workbook templates without executing spreadsheet formulas."""
import io
import posixpath
import re
from calendar import monthrange
from datetime import date
from xml.etree import ElementTree
from zipfile import ZipFile

MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
MONTHS = {
    name.lower(): i for i, name in enumerate(
        ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
         'September', 'October', 'November', 'December'), 1,
    )
}
PRODUCTS = {'pms', 'ago'}
METRICS = {'tank sales', 'cost price', 'gross sales', 'cash sales', 'total bank',
           'selling price', 'gross profit', 'net profit'}


def coordinate(value):
    column, row = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6})', value).groups()
    return column, int(row)



def column_index(column):
    index = 0
    for letter in column:
        index = index * 26 + ord(letter) - ord('A') + 1
    return index


def column_name(index):
    if index < 1:
        raise ValueError('Shared formula column out of range.')
    prefix, remainder = divmod(index - 1, 26)
    return (column_name(prefix) if prefix else '') + chr(ord('A') + remainder)


def resolve_shared_formulas(cells):
    masters = {}
    for address, cell in cells.items():
        formula = cell['formula']
        if formula and formula['text'] and 'si' in formula['attributes']:
            masters[formula['attributes']['si']] = (address, formula['text'])
    for address, cell in cells.items():
        formula = cell['formula']
        if not formula:
            continue
        formula['resolved'] = formula['text']
        key = formula['attributes'].get('si')
        if formula['text'] or key not in masters:
            continue
        anchor, expression = masters[key]
        column, row = coordinate(address)
        anchor_column, anchor_row = coordinate(anchor)

        def translate(match):
            lock_column, ref_column, lock_row, ref_row = match.groups()
            if not lock_column:
                ref_column = column_name(column_index(ref_column) + column_index(column) - column_index(anchor_column))
            if not lock_row:
                ref_row = str(int(ref_row) + row - anchor_row)
            return lock_column + ref_column + lock_row + ref_row

        formula['resolved'] = re.sub(r'(?<![A-Z0-9_])(\$?)([A-Z]{1,3})(\$?)([0-9]+)', translate, expression)


def read_workbook(name, content):
    match = re.fullmatch(r'financial transaction of ([A-Za-z]+) (\d{4})\.xlsx', name, re.I)
    if not match or match[1].lower() not in MONTHS:
        raise ValueError('Expected a month-labelled financial transaction workbook.')
    month = MONTHS[match[1].lower()]
    year = int(match[2])
    limit = monthrange(year, month)[1]
    output = []
    with ZipFile(io.BytesIO(content)) as archive:
        if len(archive.infolist()) > 1000 or sum(item.file_size for item in archive.infolist()) > 20_000_000:
            raise ValueError('Workbook exceeds the XML archive limits.')

        def xml(path):
            payload = archive.read(path)
            if b'<!DOCTYPE' in payload.upper() or b'<!ENTITY' in payload.upper():
                raise ValueError('Unsupported XML declarations.')
            return ElementTree.fromstring(payload)

        names = archive.namelist()
        shared = [
            ''.join(node.text or '' for node in item.iter(MAIN + 't'))
            for item in xml('xl/sharedStrings.xml')
        ] if 'xl/sharedStrings.xml' in names else []
        relationships = {item.get('Id'): item for item in xml('xl/_rels/workbook.xml.rels')}
        for sheet in xml('xl/workbook.xml').iter(MAIN + 'sheet'):
            relation = relationships[sheet.get(REL + 'id')]
            target = relation.get('Target')
            if relation.get('TargetMode') == 'External':
                raise ValueError('External worksheet targets are unsupported.')
            path = posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/' + target)
            document = xml(path)
            cells = {}
            for element in document.iter(MAIN + 'c'):
                address = element.get('r')
                coordinate(address)
                value = element.findtext(MAIN + 'v')
                formula = element.find(MAIN + 'f')
                kind = element.get('t', 'n')
                if kind == 's' and value is not None:
                    value = shared[int(value)]
                elif kind == 'inlineStr':
                    value = ''.join(node.text or '' for node in element.iter(MAIN + 't'))
                if value is not None or formula is not None:
                    cells[address] = {
                        'value': value, 'type': kind, 'style': element.get('s'),
                        'formula': None if formula is None else {'text': formula.text, 'attributes': formula.attrib},
                    }

            resolve_shared_formulas(cells)
            label = sheet.get('name')
            template = label.strip().lower()
            headers = {
                coordinate(key)[0]: item['value'] for key, item in cells.items()
                if coordinate(key)[1] == 2 and item['value']
            }
            dated = str(headers.get('A', '')).strip().lower() == 'date'
            tokens = {}
            if dated:
                for key, item in list(cells.items()):
                    column, row = coordinate(key)
                    if column == 'A' and row > 2 and str(item['value']).isdigit():
                        tokens[row] = int(item['value'])
                        for field_column in headers:
                            cells.setdefault(f'{field_column}{row}', {'value': None, 'type': None, 'formula': None})
            if template == 'profit and loss':
                for first, column, label_column in ((8, 'B', 'A'), (59, 'N', 'M')):
                    for row in range(first, first + 23):
                        if f'{label_column}{row}' in cells:
                            cells.setdefault(f'{column}{row}', {'value': None, 'type': None, 'formula': None})
            output.append({
                'sheet': label, 'visibility': sheet.get('state', 'visible'),
                'merged': [item.get('ref') for item in document.iter(MAIN + 'mergeCell')],
                'cells': [],
            })
            for key, item in cells.items():
                column, row = coordinate(key)
                token = tokens.get(row)
                field = str(headers.get(column, '')).strip().lower()
                item_month = MONTHS.get(field, month) if template == 'transfer to account' else month
                item_limit = monthrange(year, item_month)[1] if item_month != month else limit
                business_date = date(year, item_month, token) if token and 1 <= token <= item_limit else None
                product = template if template in PRODUCTS else (field if field in PRODUCTS else '')
                if template == 'daily sales report':
                    product = 'ago' if row == 5 else 'pms' if row == 3 or 16 <= row <= 24 else ''
                if template == 'profit and loss':
                    label_column = 'M' if column in {'M', 'N', 'O'} else 'A'
                    field = str(cells.get(f'{label_column}{row}', {}).get('value') or field).strip().lower()
                    product = field if field in PRODUCTS else ''
                if not dated or row <= 2 or column not in headers:
                    business_date = None
                output[-1]['cells'].append({
                    **item, 'coordinate': key, 'date': business_date, 'product': product,
                    'field': field, 'day_token': token, 'period': f'{year:04d}-{item_month:02d}',
                    'classification': 'manager' if item['formula'] or (
                        field in METRICS and template in PRODUCTS and row > 2
                    ) else 'missing' if item['value'] is None else 'recorded',
                })
    return output
