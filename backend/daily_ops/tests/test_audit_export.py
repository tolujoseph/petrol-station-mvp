from uuid import uuid4
from django.test import TestCase
from daily_ops.models import Station, User
from daily_ops.tests import test_financial_reconciliation


class AuditExportTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_preserves_cross_month_deposit_and_submitted_fact_history(self):
        self.prepare()
        deposit={'idempotency_key':str(uuid4()),'deposit_date':'2026-02-02','amount':'100','allocations':[{'trading_date':'2026-01-01','amount':'100'}]}
        self.assertEqual(self.client.post('/api/station/bank-deposits/',deposit,format='json').status_code,201)
        endpoint='/api/station/exports/business-audit/?start=2026-01-01&end=2026-01-31'
        data=self.client.get(endpoint+'&kind=deposit')
        self.assertEqual(data.status_code,200,data.data); self.assertEqual(data.data['count'],1)
        self.assertEqual(str(data.data['results'][0]['record']['deposit_date']),'2026-02-02')
        stage=self.client.get(endpoint+'&kind=stage&export_format=csv')
        self.assertEqual(stage.status_code,200)
        exported=b''.join(stage.streaming_content)
        self.assertIn(b'gross_cash_sales',exported); self.assertIn(b'800000',exported)
        other=Station.objects.create(name='Other audit station')
        self.assertEqual(self.client.get(endpoint+f'&station={other.id}').status_code,404)
        manager=User.objects.create_user(username='audit-export-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager); self.assertEqual(self.client.get(endpoint).status_code,404)
