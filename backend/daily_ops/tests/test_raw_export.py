from django.test import TestCase
from daily_ops.models import User
from daily_ops.tests import test_financial_reconciliation


class RawExportTests(TestCase):
    setUp = test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare = test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_raw_facts_do_not_depend_on_financial_calculation(self):
        self.prepare()
        url='/api/station/exports/submitted-facts/?start=2026-01-01&end=2026-01-01&stage=financial'
        response=self.client.get(url)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['count'],1)
        self.assertTrue(response.data['results'][0]['financial_facts'])
        csv_response=self.client.get(url+'&export_format=csv')
        self.assertEqual(csv_response.status_code,200)
        self.assertIn(b'gross_cash_sales',b''.join(csv_response.streaming_content))
        manager=User.objects.create_user(username='export-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.get(url).status_code,404)
