from decimal import Decimal
from django.test import TestCase
from daily_ops.models import FinancialCalculation, Station, User
from daily_ops.tests import test_financial_reconciliation


class PeriodReportTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_known_subtotals_and_missing_day_do_not_become_complete(self):
        self.prepare()
        self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        endpoint='/api/station/reports/periods/?start=2026-01-01&end=2026-01-02&group=monthly'
        response=self.client.get(endpoint)
        self.assertEqual(response.status_code,200,response.data)
        group=response.data['results'][0]; revenue=group['metrics']['financial.accounted_revenue']
        self.assertIsNone(revenue['total']); self.assertEqual(Decimal(revenue['known_subtotal']),800000)
        self.assertEqual(revenue['known_days'],1); self.assertIn('2026-01-02',group['missing_stage_dates'])
        product=self.client.get(endpoint+'&product=PMS').data
        self.assertTrue(product['product_profit_before_shared_expenses'])
        self.assertNotIn('banking.allocated_deposits',product['results'][0]['metrics'])
        same=self.client.get('/api/station/reports/periods/?start=2026-01-01&end=2026-01-01&group=custom').data
        self.assertEqual(Decimal(same['results'][0]['metrics']['financial.accounted_revenue']['total']),800000)
        methods=same['results'][0]['metrics']
        self.assertEqual(Decimal(methods['sales.gross_cash_sales']['total']),800000)
        self.assertEqual(Decimal(methods['sales.pos_sales']['total']),0)
        other=Station.objects.create(name='Other report station')
        self.assertEqual(self.client.get(endpoint+f'&station={other.id}').status_code,404)
        manager=User.objects.create_user(username='period-report-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager); self.assertEqual(self.client.get(endpoint).status_code,404)

    def test_stale_financial_result_is_not_aggregated(self):
        self.prepare(); result=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        FinancialCalculation.objects.filter(pk=result['id']).update(financial_revision=None)
        report=self.client.get('/api/station/reports/periods/?start=2026-01-01&end=2026-01-01&group=daily').data
        self.assertIsNone(report['results'][0]['metrics']['financial.accounted_revenue']['known_subtotal'])

    def test_missing_financial_submission_preserves_independent_expected_revenue(self):
        from daily_ops.models import ProductPrice
        from daily_ops.services.physical import calculate_day
        calculate_day(self.station,self.day.trading_date,self.user)
        for kind,amount in [('selling',1290),('landing',1197)]:
            ProductPrice.objects.create(station=self.station,product_type='PMS',kind=kind,amount=amount,effective_from='2025-01-01',created_by=self.user)
        result=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        self.assertEqual(result.status_code,201,result.data)
        expected=result.data['station']['expected_revenue']
        self.assertIsNotNone(expected)
        report=self.client.get('/api/station/reports/periods/?start=2026-01-01&end=2026-01-01&group=daily').data
        metrics=report['results'][0]['metrics']
        self.assertEqual(Decimal(metrics['financial.expected_revenue']['total']),Decimal(expected))
        self.assertIsNone(metrics['sales.pos_sales']['total'])

    def test_sales_methods_exclude_repayments_and_preserve_uncertainty(self):
        from daily_ops.api.period_reports import sales_methods
        def fact(kind, amount, product='PMS', **extra):
            return {'classification':kind,'amount':str(amount),'product':product,'financial_effect':'included','lineage_ambiguous':False,**extra}
        payload={'facts':[fact('gross_cash_sales',100),fact('pos_sales',25),fact('repayment',750),fact('pos_sales',100,financial_effect='excluded')]}
        methods=sales_methods(payload,None)
        self.assertEqual(methods['gross_cash_sales'],100); self.assertEqual(methods['pos_sales'],25)
        self.assertEqual(methods['sales_transfer'],0)
        payload['facts'].append(fact('pos_sales',50,lineage_ambiguous=True))
        self.assertIsNone(sales_methods(payload,None)['pos_sales'])
        payload['facts']=[fact('pos_sales',25)]
        self.assertIsNone(sales_methods(payload,None)['gross_cash_sales'])
        payload['facts']=[fact('gross_cash_sales',100,product='')]
        self.assertIsNone(sales_methods(payload,'PMS')['gross_cash_sales'])
        payload={'facts':[fact('gross_cash_sales',100),fact('pos_sales',200)],'unresolved_fact_ids':[7]}
        self.assertTrue(all(value is None for value in sales_methods(payload,None).values()))

    def test_period_boundaries_and_shared_expenses_remain_explicit(self):
        from daily_ops.models import StageFinancialFact
        fin=self.prepare()
        StageFinancialFact.objects.create(revision=fin,classification='expense',amount=100,product_type='',payment_method='pos')
        self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        base='/api/station/reports/periods/?start=2025-12-31&end=2026-01-02'
        yearly=self.client.get(base+'&group=yearly').data
        self.assertEqual([item['period'] for item in yearly['results']],['2025','2026'])
        weekly=self.client.get(base+'&group=weekly').data
        self.assertEqual([item['period'] for item in weekly['results']],['2026-W01'])
        one='/api/station/reports/periods/?start=2026-01-01&end=2026-01-01&group=custom'
        station=self.client.get(one).data['results'][0]['metrics']
        product=self.client.get(one+'&product=PMS').data['results'][0]['metrics']
        self.assertEqual(Decimal(station['financial.expected_net_profit']['total']),70095)
        self.assertEqual(Decimal(product['financial.expected_net_before_shared']['total']),70195)

    def test_opposing_product_discrepancies_do_not_cancel_directional_totals(self):
        from daily_ops.models import PhysicalCalculation, ProductPrice, ProductReconciliationSettings, StageFinancialFact
        fin=self.prepare(); physical=PhysicalCalculation.objects.get(station=self.station,current=True)
        physical.payload['products'].append(dict(physical.payload['products'][0],product='AGO'))
        physical.save(update_fields=['payload'])
        ProductReconciliationSettings.objects.create(station=self.station,product_type='AGO',effective_from='2025-01-01',created_by=self.user)
        for kind,amount in [('selling',1290),('landing',1197)]:
            ProductPrice.objects.create(station=self.station,product_type='AGO',kind=kind,amount=amount,effective_from='2025-01-01',created_by=self.user)
        fin.financial_facts.filter(classification='gross_cash_sales').update(amount=817150)
        StageFinancialFact.objects.create(revision=fin,classification='pos_sales',product_type='AGO',amount=821150)
        calc=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        self.assertEqual(calc.status_code,201,calc.data)
        report=self.client.get('/api/station/reports/periods/?start=2026-01-01&end=2026-01-01&group=custom').data
        metrics=report['results'][0]['metrics']
        self.assertEqual(Decimal(metrics['financial.pump_net_discrepancy']['total']),0)
        self.assertEqual(Decimal(metrics['financial.pump_shortages']['total']),2000)
        self.assertEqual(Decimal(metrics['financial.pump_excesses']['total']),2000)
