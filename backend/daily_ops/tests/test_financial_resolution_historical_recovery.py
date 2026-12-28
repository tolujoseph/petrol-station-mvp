from decimal import Decimal
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4
from django.test import TestCase, TransactionTestCase
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from daily_ops.models import FinancialAmbiguityResolution, FinancialCalculation, StageFinancialFact, StageRevision, Station, User
from daily_ops.tests import test_financial_reconciliation


class HistoricalResolutionRecoveryTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare
    resolution='/api/trading-days/2026-01-01/financial-ambiguity-resolutions/'
    calculation='/api/trading-days/2026-01-01/financial-reconciliation/'

    def failed_resolution(self):
        fin=self.prepare()
        fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=250,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        prior=self.client.post(self.calculation).data
        request={'expected_revision':fin.id,'idempotency_key':str(uuid4()),'reason':'Verified original documents',
                 'decisions':[{'fact_id':fact.id,'decision':'duplicate','reason':'Duplicate confirmed'}]}
        with patch('daily_ops.api.financial_resolution.calculate_day',side_effect=RuntimeError('failure')):
            response=self.client.post(self.resolution,request,format='json')
        self.assertEqual(response.status_code,201,response.data)
        record=FinancialAmbiguityResolution.objects.get(pk=response.data['id'])
        self.assertIsNone(record.result_calculation_id); self.assertEqual(record.previous_calculation_id,prior['id'])
        return record

    def later_correction(self, revision_id, manager, sales):
        self.client.force_authenticate(manager)
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'expected_official_revision':revision_id,'reason':'Additional sales correction'},format='json')
        self.assertEqual(draft.status_code,201,draft.data)
        facts=[{'id':f['id'],'amount':str(sales) if f['classification']=='gross_cash_sales' else f['amount'],
                **({'description':'Station expense'} if f['classification']=='expense' and not f['description'] else {})} for f in draft.data['financial_facts']]
        changed=self.client.patch(f'/api/stage-revisions/{draft.data["id"]}/',{'expected_version':draft.data['version'],'financial_facts':facts,'confirmed_none':['pos_sales','sales_transfer','credit_sales']},format='json')
        self.assertEqual(changed.status_code,200,changed.data)
        submitted=self.client.post(f'/api/stage-revisions/{draft.data["id"]}/submit/',{'expected_version':changed.data['version']},format='json')
        self.assertEqual(submitted.status_code,200,submitted.data)
        return submitted.data['id']

    def test_superseded_after_multiple_corrections_recovers_original_impact(self):
        record=self.failed_resolution(); self.assertIsNotNone(record.impact_snapshot)
        manager=User.objects.create_user(username='history-manager',station=self.station,role='manager')
        # Change the price after resolution: a later result must not become the historical impact.
        price=self.client.post('/api/station/prices/',{'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2025-06-01','reason':'New verified price'},format='json')
        self.assertEqual(price.status_code,201,price.data)
        later=self.later_correction(record.revision_id,manager,810000)
        latest=self.later_correction(later,manager,820000)
        self.client.force_authenticate(self.user)
        official=self.client.post(self.calculation); self.assertEqual(official.status_code,200,official.data)  # Already calculated.
        current_id=official.data['id']; self.assertEqual(official.data['financial_revision'],latest)
        self.assertEqual(Decimal(official.data['station']['accounted_revenue']),820000)
        self.assertEqual(Decimal(official.data['products'][0]['selling_price']['amount']),1300)
        endpoint=f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/'
        self.client.force_authenticate(manager); self.assertEqual(self.client.post(endpoint,{},format='json').status_code,404)
        other=Station.objects.create(name='Foreign station'); foreign=User.objects.create_user(username='foreign-impact',station=other,role='owner')
        self.client.force_authenticate(foreign); self.assertEqual(self.client.post(endpoint,{},format='json').status_code,404)
        self.client.force_authenticate(self.user)
        with patch('daily_ops.services.financial_impact.FinancialCalculation.objects.create',side_effect=RuntimeError('failed historical write')):
            with self.assertRaises(RuntimeError): self.client.post(endpoint,{},format='json')
        record.refresh_from_db(); self.assertIsNone(record.result_calculation_id)
        self.assertTrue(FinancialCalculation.objects.get(pk=current_id).current)
        recovered=self.client.post(endpoint,{},format='json'); self.assertEqual(recovered.status_code,201,recovered.data)
        self.assertEqual(recovered.data['impact_recovery']['by'],self.user.id)
        impact=recovered.data['financial_impact']['after']
        self.assertEqual(Decimal(impact['station']['accounted_revenue']),800000)
        self.assertEqual(Decimal(impact['station']['expected_revenue']),806895)
        record.refresh_from_db(); historical=record.result_calculation
        self.assertFalse(historical.current); self.assertEqual(historical.financial_revision_id,record.revision_id)
        self.assertEqual(Decimal(historical.payload['products'][0]['selling_price']['amount']),1290)
        self.assertEqual(historical.physical_calculation_id,record.impact_physical_calculation_id)
        self.assertEqual(self.client.get(self.calculation).data['id'],current_id)
        self.assertTrue(FinancialCalculation.objects.get(pk=current_id).current)
        again=self.client.post(endpoint,{},format='json'); self.assertEqual(again.status_code,200); self.assertTrue(again.data['replayed'])
        self.assertEqual(again.data['financial_impact']['after']['id'],historical.id)
        # The price change calculated this revision once; recovery adds exactly one more.
        self.assertEqual(FinancialCalculation.objects.filter(financial_revision_id=record.revision_id).count(),2)

    def test_missing_snapshot_is_explicitly_unavailable_and_never_uses_current(self):
        record=self.failed_resolution()
        FinancialAmbiguityResolution.objects.filter(pk=record.id).update(impact_snapshot=None,impact_recovery_reason='',impact_recovery_status='pending')
        manager=User.objects.create_user(username='missing-history-manager',station=self.station,role='manager')
        self.later_correction(record.revision_id,manager,810000)
        current=self.client.post(self.calculation).data
        self.client.force_authenticate(self.user)
        endpoint=f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/'
        response=self.client.post(endpoint,{},format='json'); self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['impact_recovery']['status'],'unavailable')
        self.assertEqual(response.data['impact_recovery']['by'],self.user.id)
        self.assertIn('not retained',response.data['impact_recovery']['reason'])
        self.assertIsNone(response.data['financial_impact']['after'])
        timestamp=response.data['impact_recovery']['at']
        again=self.client.post(endpoint,{},format='json'); self.assertEqual(again.data['impact_recovery']['at'],timestamp)
        record.refresh_from_db(); self.assertIsNone(record.result_calculation_id)
        self.assertEqual(self.client.get(self.calculation).data['id'],current['id'])

    def test_same_revision_new_price_does_not_replace_original_impact(self):
        record=self.failed_resolution()
        updated=self.client.post('/api/station/prices/',{'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2025-06-01','reason':'Verified new price'},format='json')
        self.assertEqual(updated.status_code,201,updated.data)
        official=self.client.post(self.calculation); self.assertEqual(official.status_code,200,official.data)  # Already calculated.
        self.assertEqual(official.data['financial_revision'],record.revision_id)
        self.assertEqual(Decimal(official.data['products'][0]['selling_price']['amount']),1300)
        record.refresh_from_db(); self.assertIsNone(record.result_calculation_id)
        recovered=self.client.post(f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/',{},format='json')
        self.assertEqual(recovered.status_code,201,recovered.data)
        record.refresh_from_db()
        self.assertEqual(Decimal(record.result_calculation.payload['products'][0]['selling_price']['amount']),1290)
        self.assertFalse(record.result_calculation.current)
        self.assertEqual(self.client.get(self.calculation).data['id'],official.data['id'])

    def test_legacy_attached_result_is_not_certified_or_replaced(self):
        record=self.failed_resolution()
        self.client.post('/api/station/prices/',{'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2025-06-01','reason':'New price'},format='json')
        current=self.client.post(self.calculation).data
        result=FinancialCalculation.objects.get(pk=current['id'])
        self.assertEqual(Decimal(result.payload['products'][0]['selling_price']['amount']),1300)
        FinancialAmbiguityResolution.objects.filter(pk=record.id).update(
            impact_snapshot=None,result_calculation=result,impact_recovery_status='complete',impact_recovery_reason='')
        history=self.client.get(self.resolution+'?history=true')
        row=next(item for item in history.data if item['id']==record.id)
        self.assertEqual(row['impact_recovery']['status'],'unavailable')
        self.assertIn('cannot be verified',row['impact_recovery']['reason'])
        self.assertIsNone(row['financial_impact']['after'])
        endpoint=f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/'
        for _ in range(2):
            response=self.client.post(endpoint,{},format='json')
            self.assertEqual(response.status_code,200)
            self.assertIsNone(response.data['financial_impact']['after'])
            self.assertEqual(response.data['impact_recovery']['status'],'unavailable')
        record.refresh_from_db()
        self.assertEqual(record.result_calculation_id,result.id)
        self.assertEqual(self.client.get(self.calculation).data['id'],result.id)
        self.assertTrue(FinancialCalculation.objects.get(pk=result.id).current)

    def test_provenance_matrix_is_consistent_for_attachment_serialization_and_recovery(self):
        from daily_ops.api.financial_resolution import resolution_detail
        from daily_ops.services.financial_impact import attach_matching_impact, recover_impact, verified_impact
        from daily_ops.services.financial_impact_provenance_v1 import validate_impact
        record=self.failed_resolution()
        original=deepcopy(record.impact_snapshot)
        op=record.impact_operational_revision
        physical=record.impact_physical_calculation
        foreign=Station.objects.create(name='Foreign provenance')
        from daily_ops.models import TradingDay
        foreign_day=TradingDay.objects.create(station=foreign,trading_date=self.day.trading_date)
        foreign_op=StageRevision.objects.create(day=foreign_day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now())
        for case in ('missing_physical','missing_snapshot','malformed','mismatched_facts','foreign_operation','valid'):
            with self.subTest(case=case):
                snapshot=deepcopy(original); operation=op; source=physical
                if case=='missing_physical': source=None
                if case=='missing_snapshot': snapshot=None
                if case=='malformed': snapshot['payload']['facts']='invalid'
                if case=='mismatched_facts': snapshot['payload']['facts'][0]['amount']='999999'
                if case=='foreign_operation': operation=foreign_op; source=None
                FinancialAmbiguityResolution.objects.filter(pk=record.id).update(impact_snapshot=snapshot,impact_operational_revision=operation,impact_physical_calculation=source,result_calculation=None,impact_recovery_status='pending',impact_recovery_reason='')
                record.refresh_from_db()
                candidate=FinancialCalculation.objects.create(station=self.station,trading_date=self.day.trading_date,financial_revision=record.revision,operational_revision=operation,physical_calculation=source,calculated_by=self.user,current=False,status=original['payload']['status'],payload=original['payload'])
                expected=case=='valid'
                self.assertEqual(validate_impact(record),expected)
                self.assertEqual(verified_impact(record,candidate),expected)
                attach_matching_impact(candidate); record.refresh_from_db()
                self.assertEqual(record.result_calculation_id==candidate.id,expected)
                FinancialAmbiguityResolution.objects.filter(pk=record.id).update(result_calculation=candidate)
                record.refresh_from_db(); detail=resolution_detail(record)
                self.assertEqual(detail['financial_impact']['after'] is not None,expected)
                FinancialAmbiguityResolution.objects.filter(pk=record.id).update(result_calculation=None,impact_recovery_status='pending',impact_recovery_reason='')
                recovered,result,created=recover_impact(self.station,record.id,self.user)
                self.assertEqual(created,expected)
                self.assertEqual(result is not None,expected)
                if not expected: self.assertEqual(recovered.impact_recovery_status,'unavailable')

    def test_capture_failure_stays_visible_and_does_not_undo_resolution(self):
        fin=self.prepare(); fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=5,payment_method='cash',lineage_ambiguous=True)
        request={'expected_revision':fin.id,'idempotency_key':str(uuid4()),'reason':'Owner reviewed', 'decisions':[{'fact_id':fact.id,'decision':'duplicate','reason':'Duplicate'}]}
        with patch('daily_ops.services.financial.calculate',side_effect=RuntimeError('capture unavailable')):
            response=self.client.post(self.resolution,request,format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['impact_recovery']['status'],'unavailable')
        self.assertIn('could not be captured',response.data['impact_recovery']['reason'])
        self.assertTrue(StageRevision.objects.filter(pk=response.data['revision'],status='submitted').exists())
        self.assertEqual(FinancialAmbiguityResolution.objects.filter(pk=response.data['id']).count(),1)

    def test_inconsistent_snapshot_is_not_published(self):
        record=self.failed_resolution()
        snapshot=record.impact_snapshot
        snapshot['payload']['facts'][0]['amount']='999999'
        FinancialAmbiguityResolution.objects.filter(pk=record.id).update(impact_snapshot=snapshot)
        manager=User.objects.create_user(username='corrupt-impact-manager',station=self.station,role='manager')
        self.later_correction(record.revision_id,manager,810000)
        current=self.client.post(self.calculation).data
        self.client.force_authenticate(self.user)
        recovered=self.client.post(f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/',{},format='json')
        self.assertEqual(recovered.status_code,200,recovered.data)
        self.assertEqual(recovered.data['impact_recovery']['status'],'unavailable')
        self.assertIsNone(recovered.data['financial_impact']['after'])
        self.assertEqual(self.client.get(self.calculation).data['id'],current['id'])

    def test_missing_original_physical_dependency_stays_partial_after_supersession(self):
        from daily_ops.services.physical import invalidate
        fin=self.prepare()
        invalidate(self.station,self.day.trading_date,'Physical data requires review')
        fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=5,payment_method='cash',lineage_ambiguous=True)
        request={'expected_revision':fin.id,'idempotency_key':str(uuid4()),'reason':'Owner reviewed', 'decisions':[{'fact_id':fact.id,'decision':'duplicate','reason':'Duplicate'}]}
        with patch('daily_ops.api.financial_resolution.calculate_day',side_effect=RuntimeError('failure')):
            response=self.client.post(self.resolution,request,format='json')
        self.assertEqual(response.status_code,201,response.data)
        record=FinancialAmbiguityResolution.objects.get(pk=response.data['id'])
        self.assertIsNone(record.impact_physical_calculation_id)
        manager=User.objects.create_user(username='partial-impact-manager',station=self.station,role='manager')
        self.later_correction(record.revision_id,manager,810000)
        current=self.client.post(self.calculation).data
        self.client.force_authenticate(self.user)
        recovered=self.client.post(f'/api/station/financial-ambiguity-resolutions/{record.id}/recover-impact/',{},format='json')
        self.assertEqual(recovered.status_code,201,recovered.data)
        self.assertEqual(recovered.data['impact_recovery']['status'],'partial')
        self.assertIn('incomplete',recovered.data['impact_recovery']['reason'])
        self.assertIsNone(recovered.data['financial_impact']['after']['station']['expected_revenue'])
        self.assertEqual(Decimal(recovered.data['financial_impact']['after']['station']['accounted_revenue']),800000)
        self.assertEqual(self.client.get(self.calculation).data['id'],current['id'])


class HistoricalImpactMigrationTests(TransactionTestCase):
    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()

    def test_0045_preserves_but_uncertifies_missing_physical_reference(self):
        old=[('daily_ops','0044_verify_resolution_impact_provenance')]
        new=[('daily_ops','0045_validate_impact_provenance')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Missing physical migration')
        user=apps.get_model('daily_ops','User').objects.create(username='missing-physical-owner',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        Revision=apps.get_model('daily_ops','StageRevision')
        op=Revision.objects.create(day_id=day.id,stage='operational',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        first=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        revision=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=first.id)
        payload={'status':'available','facts':[],'products':[{'status':'available','reasons':[]}],'station':{},'cash':{},'reasons':[]}
        result=apps.get_model('daily_ops','FinancialCalculation').objects.create(station_id=station.id,trading_date='2026-01-01',financial_revision_id=revision.id,operational_revision_id=op.id,calculated_by_id=user.id,current=True,status='available',payload=payload)
        row=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.create(station_id=station.id,previous_revision_id=first.id,revision_id=revision.id,actor_id=user.id,request_key=uuid4(),fingerprint='d'*64,decisions=[{'reason':'preserved'}],result_calculation_id=result.id,impact_snapshot={'version':1,'financial_revision':revision.id,'payload':payload},impact_operational_revision_id=op.id,impact_recovery_status='complete')
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.get(pk=row.id)
        self.assertEqual(saved.impact_recovery_status,'unavailable')
        self.assertEqual(saved.result_calculation_id,result.id); self.assertEqual(saved.decisions,row.decisions)
        retained=apps.get_model('daily_ops','FinancialCalculation').objects.get(pk=result.id)
        self.assertTrue(retained.current); self.assertEqual(retained.payload,payload)

    def test_preexisting_resolution_preserves_decisions_without_inventing_snapshot(self):
        old=[('daily_ops','0042_stagefinancialfact_financial_effect_and_more')]
        new=[('daily_ops','0043_financialambiguityresolution_impact_recovery_at_and_more')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Old impact')
        user=apps.get_model('daily_ops','User').objects.create(username='impact-migration',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        Revision=apps.get_model('daily_ops','StageRevision')
        first=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        corrected=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=first.id,correction_reason='Audited')
        record=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.create(station_id=station.id,previous_revision_id=first.id,revision_id=corrected.id,actor_id=user.id,request_key=uuid4(),fingerprint='a'*64,decisions=[{'decision':'duplicate','original':{'amount':'100'}}])
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.get(pk=record.id)
        self.assertIsNone(saved.impact_snapshot); self.assertIsNone(saved.result_calculation_id)
        self.assertEqual(saved.decisions[0]['original']['amount'],'100'); self.assertEqual(saved.impact_recovery_status,'unavailable')
        self.assertIn('not retained',saved.impact_recovery_reason); self.assertIsNotNone(saved.impact_recovery_at)

    def test_0044_uncertifies_legacy_attached_result_and_preserves_verified(self):
        old=[('daily_ops','0043_financialambiguityresolution_impact_recovery_at_and_more')]
        new=[('daily_ops','0044_verify_resolution_impact_provenance')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Certification migration')
        user=apps.get_model('daily_ops','User').objects.create(username='certification-owner',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        Revision=apps.get_model('daily_ops','StageRevision')
        first=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        corrected=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=first.id,correction_reason='Audited')
        payload={'status':'available','products':[{'selling_price':{'amount':'1300'}}]}
        Calculation=apps.get_model('daily_ops','FinancialCalculation')
        result=Calculation.objects.create(station_id=station.id,trading_date=day.trading_date,financial_revision_id=corrected.id,calculated_by_id=user.id,current=True,status='available',payload=payload)
        Resolution=apps.get_model('daily_ops','FinancialAmbiguityResolution')
        row=Resolution.objects.create(station_id=station.id,previous_revision_id=first.id,revision_id=corrected.id,actor_id=user.id,request_key=uuid4(),fingerprint='b'*64,decisions=[{'decision':'duplicate'}],result_calculation_id=result.id,impact_recovery_status='complete')
        newer=Revision.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=corrected.id,correction_reason='New resolution')
        newer_result=Calculation.objects.create(station_id=station.id,trading_date=day.trading_date,financial_revision_id=newer.id,calculated_by_id=user.id,current=False,status='available',payload=payload)
        verified=Resolution.objects.create(station_id=station.id,previous_revision_id=corrected.id,revision_id=newer.id,actor_id=user.id,request_key=uuid4(),fingerprint='c'*64,decisions=[],result_calculation_id=newer_result.id,impact_snapshot={'version':1,'financial_revision':newer.id,'payload':payload},impact_recovery_status='complete')
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.get(pk=row.id)
        self.assertEqual(saved.impact_recovery_status,'unavailable')
        self.assertIn('cannot be verified',saved.impact_recovery_reason)
        self.assertEqual(saved.result_calculation_id,result.id)
        self.assertEqual(saved.decisions,[{'decision':'duplicate'}])
        retained=apps.get_model('daily_ops','FinancialCalculation').objects.get(pk=result.id)
        self.assertEqual(retained.payload,payload); self.assertTrue(retained.current)
        verified_after=apps.get_model('daily_ops','FinancialAmbiguityResolution').objects.get(pk=verified.id)
        self.assertEqual(verified_after.impact_recovery_status,'complete')
        self.assertEqual(verified_after.result_calculation_id,newer_result.id)
