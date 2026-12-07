from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile
from django.test import TestCase
from daily_ops.models import User
from daily_ops.tests import test_financial_reconciliation


class ReportExportTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_period_export_contains_honest_completeness_in_both_formats(self):
        self.prepare(); self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        url='/api/station/exports/period-report/?start=2026-01-01&end=2026-01-02&group=monthly'
        sheet=self.client.get(url+'&export_format=xlsx')
        self.assertEqual(sheet.status_code,200)
        with ZipFile(BytesIO(sheet.content)) as archive:
            for name in archive.namelist(): ElementTree.fromstring(archive.read(name))
            content=archive.read('xl/worksheets/sheet1.xml')
        self.assertIn(b'financial.accounted_revenue',content)
        self.assertIn(b'unavailable',content); self.assertIn(b'800000',content)
        report=self.client.get(url+'&export_format=pdf')
        self.assertEqual(report.status_code,200); self.assertTrue(report.content.startswith(b'%PDF-1.4'))
        self.assertIn(b'financial.accounted_revenue',report.content)
        self.assertIn(b'unavailable',report.content); self.assertIn(b'800000',report.content)
        self.assertEqual(report['Cache-Control'],'private, no-store')
        manager=User.objects.create_user(username='report-export-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager); self.assertEqual(self.client.get(url+'&export_format=pdf').status_code,404)

    def test_inventory_and_discrepancy_exports_are_scoped_and_source_dated(self):
        from daily_ops.services.physical import calculate_day
        from daily_ops.services.alerts import refresh_day_for_system
        calculate_day(self.station,self.day.trading_date,self.user)
        refresh_day_for_system(self.station,self.day.trading_date)
        base='/api/station/exports/period-report/?export_format=xlsx'
        inventory=self.client.get(base+'&report_type=inventory&product=PMS')
        self.assertEqual(inventory.status_code,200)
        with ZipFile(BytesIO(inventory.content)) as archive:
            sheet=archive.read('xl/worksheets/sheet1.xml')
        self.assertIn(b'2026-01-01',sheet); self.assertIn(b'900',sheet)
        alerts=self.client.get(base+'&report_type=alerts&kind=raw_physical&product=PMS')
        self.assertEqual(alerts.status_code,200)
        with ZipFile(BytesIO(alerts.content)) as archive:
            self.assertIn(b'raw_physical',archive.read('xl/worksheets/sheet1.xml'))
        self.assertEqual(self.client.get(base+'&report_type=inventory&station=999999').status_code,404)
