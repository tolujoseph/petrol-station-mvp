from django.test import TestCase
from daily_ops.models import User
from daily_ops.tests import test_financial_reconciliation


class OversightTests(TestCase):
    setUp = test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare = test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_missing_and_partial_days_are_not_summed_or_hidden(self):
        self.prepare()
        self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        url='/api/station/oversight/daily/?start=2026-01-01&end=2026-01-02'
        response=self.client.get(url)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['count'],2)
        self.assertIsNotNone(response.data['results'][0]['financial']['result'])
        self.assertEqual(response.data['results'][1]['stages']['financial']['state'],'missing')
        self.assertIsNone(response.data['results'][1]['financial']['result'])
        filtered=self.client.get(url+'&product=PMS').data['results'][0]
        self.assertIsNone(filtered['banking'])
        self.assertTrue(filtered['financial']['result']['station_totals_omitted'])
        manager=User.objects.create_user(username='oversight-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.get(url).status_code,404)
