"""Inventory evidence references before storage recovery or orphan review."""
import json
from pathlib import PurePosixPath

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand

from daily_ops.models import (BankDepositEvidence, BankEvidenceRecovery, EvidenceRecovery,
                              PumpReadingEvidence, StageEvidence, TankReadingEvidence)


PREFIXES = ('reading_evidence', 'stage_evidence', 'stage_evidence_recovery',
            'bank_evidence', 'bank_evidence_recovery')


class Command(BaseCommand):
    help = 'Report missing files and candidate orphans in private evidence storage.'

    def handle(self, *args, **options):
        references = set()
        for model, field in (
            (StageEvidence, 'file'), (EvidenceRecovery, 'storage_name'),
            (BankDepositEvidence, 'file'), (BankEvidenceRecovery, 'storage_name'),
            (PumpReadingEvidence, 'image'), (TankReadingEvidence, 'image'),
        ):
            references.update(model.objects.exclude(**{field: ''}).values_list(field, flat=True))

        objects = set()
        pending = list(PREFIXES)
        while pending:
            prefix = PurePosixPath(pending.pop())
            try:
                directories, files = default_storage.listdir(str(prefix))
            except FileNotFoundError:
                continue
            pending.extend(str(prefix / directory) for directory in directories)
            objects.update(str(prefix / file) for file in files)

        missing = sorted(name for name in references - objects if not default_storage.exists(name))
        self.stdout.write(json.dumps({
            'missing': missing,
            'candidate_orphans': sorted(objects - references),
        }))
