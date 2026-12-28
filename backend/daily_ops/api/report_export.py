"""Owner-only period report exports generated from the same authoritative report."""
from io import BytesIO
import json
from textwrap import wrap
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
from django.http import HttpResponse, Http404
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from .period_reports import PeriodReportView, impossible_note
from .foundation import station_for


METER_SERIES={'reported_pump_volume','platform_chargeable_volume','platform_pump_revenue','platform_pump_gross_profit','platform_pump_net_profit','raw_pump_minus_stock'}


def metric_note(value):
    notes=[impossible_note(value['reading_impossible_dates'])] if value.get('reading_impossible_dates') else []
    if not value['complete']: notes.append(f"Incomplete: {value['known_days']} of {value['expected_days']} days known.")
    return ' '.join(notes)


def inventory_note(tank):
    if tank['closing_stock'] is None: return 'No tank reading is recorded.'
    if tank['capacity_exceeded']: return "Not reliable: the closing reading is above the tank's capacity."
    return '' if tank['historical_capacity_known'] else 'No capacity was recorded for this date, so an impossible reading cannot be caught.'


def alert_note(details):
    notes=[]
    if details.get('reading_impossible'): notes.append('Not reliable: the figure rests on an impossible meter reading.')
    if details.get('above_capacity'): notes.append("A reading or delivery is above the tank's capacity.")
    if details.get('at_least'): notes.append('This is the least shortage, not an exact figure.')
    return ' '.join(notes)


def xml_text(value):
    text=str(value)
    text=''.join(c for c in text if c in '\t\n\r' or 0x20<=ord(c)<=0xD7FF or 0xE000<=ord(c)<=0xFFFD or 0x10000<=ord(c)<=0x10FFFF)
    return escape(text)


def xlsx(rows):
    out=BytesIO()
    def cell_index(n):
        value=''
        while n:
            n,remainder=divmod(n-1,26); value=chr(65+remainder)+value
        return value
    sheet=['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
    for index,row in enumerate(rows,1):
        cells=''.join(f'<c r="{cell_index(col)}{index}" t="inlineStr"><is><t xml:space="preserve">{xml_text(value)}</t></is></c>' for col,value in enumerate(row,1))
        sheet.append(f'<row r="{index}">{cells}</row>')
    sheet.append('</sheetData></worksheet>')
    with ZipFile(out,'w',ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml','''<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>''')
        z.writestr('_rels/.rels','''<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
        z.writestr('xl/workbook.xml','''<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Period report" sheetId="1" r:id="rId1"/></sheets></workbook>''')
        z.writestr('xl/_rels/workbook.xml.rels','''<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>''')
        z.writestr('xl/worksheets/sheet1.xml',''.join(sheet))
    return out.getvalue()


def pdf(lines):
    chunks=[lines[i:i+45] for i in range(0,len(lines),45)] or [[]]
    objects=[None,None,b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    pages=[]
    for chunk in chunks:
        page_id=len(objects)+1; content_id=page_id+1; pages.append(page_id)
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>'.encode())
        commands=['BT /F1 8 Tf 36 755 Td 15 TL']
        for line in chunk:
            safe=line.encode('latin-1','replace').decode('latin-1').replace('\\','\\\\').replace('(','\\(').replace(')','\\)')
            commands.append(f'({safe}) Tj T*')
        commands.append('ET')
        stream='\n'.join(commands).encode('latin-1')
        objects.append(f'<< /Length {len(stream)} >>\nstream\n'.encode()+stream+b'\nendstream')
    objects[0]=b'<< /Type /Catalog /Pages 2 0 R >>'
    objects[1]=f'<< /Type /Pages /Count {len(pages)} /Kids [{" ".join(str(p)+" 0 R" for p in pages)}] >>'.encode()
    result=bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'); offsets=[0]
    for i,obj in enumerate(objects,1):
        offsets.append(len(result)); result.extend(f'{i} 0 obj\n'.encode()+obj+b'\nendobj\n')
    xref=len(result); result.extend(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]: result.extend(f'{offset:010d} 00000 n \n'.encode())
    result.extend(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    return bytes(result)


class PeriodReportExportView(APIView):
    permission_classes=[IsAuthenticated]

    def get(self,request):
        kind=request.query_params.get('export_format')
        if kind not in ('xlsx','pdf'): raise serializers.ValidationError({'export_format':'Use xlsx or pdf.'})
        if request.query_params.get('page','1') != '1': raise serializers.ValidationError({'page':'Exports include the full selected range; omit page.'})
        station=station_for(request.user,request=request,write=True)
        if request.query_params.get('station') and request.query_params['station'] != str(station.id): raise Http404
        report_type=request.query_params.get('report_type','period')
        rows=[['Operational report; not statutory accounts'],['Station',station.id,'Generated UTC',timezone.now()]]
        if report_type=='period':
            report=PeriodReportView().get(request).data
            if report['count']>50: raise serializers.ValidationError({'group':'Narrow the date range or select a larger grouping; exports allow at most 50 periods.'})
            if any(period['notes'] for period in report['results']):
                rows.append(['Read the notes: some totals in this report are incomplete or not reliable.'])
            rows += [['Range',report['start'],report['end'],'Group',report['group'],'Product',report['product'] or 'All',
                      'Product profit excludes shared expenses',str(report['product_profit_before_shared_expenses'])],
                     ['Period','Metric','Complete','Total','Known subtotal','Known days','Expected days','Note']]
            for period in report['results']:
                rows.extend([period['period'],'Note',note] for note in period['notes'])
                for name,value in period['metrics'].items():
                    rows.append([period['period'],name,str(value['complete']),value['total'] if value['total'] is not None else 'unavailable',
                                 value['known_subtotal'] if value['known_subtotal'] is not None else 'unavailable',value['known_days'],value['expected_days'],metric_note(value)])
            if any(period.get('source_coverage') for period in report['results']):
                rows.append(['Period', 'Metric', 'Source', 'Basis', 'Known subtotal',
                             'Available days', 'Expected days', 'Completeness', 'Comparability', 'Note'])
            for period in report['results']:
                for name, coverage in period.get('source_coverage', {}).items():
                    for series in coverage['series']:
                        rows.append([period['period'], name, series['source'], series['basis'],
                                     series['known_subtotal'], series['available'], coverage['expected'],
                                     'Complete' if coverage['complete'] else 'Partial',
                                     'Comparable' if coverage['comparable'] else 'Separate bases',
                                     impossible_note(period['reading_impossible_dates']) if period['reading_impossible_dates']
                                     and series['source'] == 'ordinary' and name in METER_SERIES else ''])
        elif report_type=='inventory':
            from .physical import InventoryView
            if request.query_params.get('start') or request.query_params.get('end'):
                raise serializers.ValidationError({'detail':'Inventory export is a current source-dated snapshot; date filters are not supported.'})
            product=request.query_params.get('product')
            if product and product not in ('PMS','AGO'): raise serializers.ValidationError({'product':'Use PMS or AGO.'})
            result=InventoryView().get(request).data
            rows += [['Inventory snapshot','Product',product or 'All'], ['Tank','Product','Source date','Closing stock','Capacity','Utilisation','Low stock','Threshold','Fresh','Note']]
            for tank in result['tanks']:
                if product and tank['product']!=product: continue
                rows.append([tank['tank'],tank['product'],tank['trading_date'] or 'unavailable',
                             *[tank[key] if tank[key] is not None else 'unavailable' for key in ('closing_stock','capacity','capacity_utilisation','low_stock','low_stock_threshold','fresh')],inventory_note(tank)])
        elif report_type=='alerts':
            from .alerts import AlertListView
            report=AlertListView().get(request).data
            if report['count']>50: raise serializers.ValidationError({'detail':'Narrow the alert filters; exports allow at most 50 alerts.'})
            filters={key:request.query_params[key] for key in ('start','end','active','kind','product','review_status') if key in request.query_params}
            rows += [['Alert filters',json.dumps(filters,cls=DjangoJSONEncoder,sort_keys=True)],
                     ['Date','Type','Subject','Detected active','Review state','Source details','Review history','Note']]
            for item in report['results']:
                rows.append([item['trading_date'],item['kind'],item['subject'],item['active'],item['review_status'],
                             json.dumps(item['details'],cls=DjangoJSONEncoder,sort_keys=True),json.dumps(item['reviews'],cls=DjangoJSONEncoder,sort_keys=True),alert_note(item['details'])])
        else:
            raise serializers.ValidationError({'report_type':'Use period, inventory or alerts.'})
        if kind=='xlsx':
            content=xlsx(rows); content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        else:
            lines=['Operational report; not statutory accounts.']
            for row in rows:
                lines.extend(wrap(' | '.join(map(str,row)), width=110, break_long_words=True, break_on_hyphens=False) or [''])
            content=pdf(lines); content_type='application/pdf'
        response=HttpResponse(content,content_type=content_type)
        response['Content-Disposition']=f'attachment; filename="station-period-report.{kind}"'
        response['Cache-Control']='private, no-store'
        response['X-Content-Type-Options']='nosniff'
        return response
