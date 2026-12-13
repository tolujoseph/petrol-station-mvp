import json
import os
import re
from collections import Counter
from datetime import date
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection
from django.http import Http404

from daily_ops.models import Station, User
from daily_ops.services.access import can_access_station
from daily_ops.services.historical_import import apply, audit_event, digest, prepare


def local_target():
    db = connection.settings_dict
    return (settings.DEBUG and connection.vendor == 'postgresql'
            and not os.environ.get('DATABASE_URL') and (db.get('HOST') or '').startswith('/')
            and db['NAME'] == os.environ.get('HISTORICAL_LOCAL_DATABASE'))


def argument_context(args):
    """Read only exact flags, and only before the positional argument delimiter."""
    context = {}
    fields = {'--apply', '--station', '--operator'}
    for index, token in enumerate(args):
        if token == '--':
            break
        flag, separator, value = token.partition('=')
        if flag not in fields:
            continue
        if not separator:
            value = args[index + 1] if index + 1 < len(args) else ''
        context[flag] = value
    return context


def context_id(value):
    if value and re.fullmatch(r'[0-9]{1,19}', value):
        identifier = int(value)
        if 0 < identifier <= 2**63 - 1:
            return identifier
    return None


class Command(BaseCommand):
    help = 'Review or apply a station-scoped historical workbook bundle.'

    def create_parser(self, prog_name, subcommand, **kwargs):
        # Exact option names make the audit decision agree with CLI parsing.
        parser = super().create_parser(prog_name, subcommand, allow_abbrev=False, **kwargs)
        parse_args = parser.parse_args

        def audited_parse(args=None, namespace=None):
            try:
                return parse_args(args, namespace)
            except (CommandError, SystemExit) as exc:
                if isinstance(exc, CommandError) or exc.code == 2:
                    context = argument_context(args or ())
                    if '--apply' in context and local_target():
                        try:
                            audit_event(uuid4(), context_id(context.get('--station')),
                                        context_id(context.get('--operator')), '', context['--apply'],
                                        'rejected', failure_category='arguments')
                        except DatabaseError:
                            # Preserve the argument diagnostic when audit storage is unavailable.
                            pass
                raise

        parser.parse_args = audited_parse
        return parser

    def add_arguments(self, parser):
        for argument in ('organisation', 'station', 'operator'):
            parser.add_argument(f'--{argument}', required=True, type=int)
        parser.add_argument('--start', required=True, metavar='YYYY-MM-DD')
        parser.add_argument('--end', required=True, metavar='YYYY-MM-DD')
        parser.add_argument('--decisions', type=Path)
        parser.add_argument('--reason', default='')
        parser.add_argument('--apply', metavar='REVIEWED_DIGEST')
        parser.add_argument('files', nargs='+', type=Path)

    def handle(self, *args, **options):
        if not local_target():
            raise CommandError('Historical import requires an explicitly selected local PostgreSQL review database.')
        try:
            start, end = (value if isinstance(value, date) else date.fromisoformat(value)
                          for value in (options['start'], options['end']))
            if start > end or (end - start).days > 366:
                raise ValueError
        except ValueError as exc:
            if options['apply'] is not None:
                audit_event(uuid4(), context_id(str(options['station'])), context_id(str(options['operator'])), '', options['apply'],
                            'rejected', failure_category='date_scope')
            raise CommandError('Select a valid date interval of up to 367 days.') from exc
        station = Station.objects.filter(pk=options['station'], organization_id=options['organisation']).first()
        operator = User.objects.filter(pk=options['operator'], role=User.Role.OWNER).first()
        if operator is None or not can_access_station(operator, station):
            if options['apply'] is not None:
                audit_event(uuid4(), context_id(str(options['station'])), context_id(str(options['operator'])), '', options['apply'],
                            'rejected', failure_category='authorization')
            raise CommandError('Operator is not an authorized owner of the selected station.')
        applying = False
        try:
            sources = []
            for path in options['files']:
                with path.open('rb') as stream:
                    content = stream.read(2_000_001)
                if len(content) > 2_000_000:
                    raise ValueError('Workbook exceeds size limit.')
                sources.append((path.name, content))
            decisions = json.loads(options['decisions'].read_text()) if options['decisions'] else []
            if not isinstance(decisions, list):
                raise ValueError('Review decisions must be a JSON array.')
            if options['apply'] is not None:
                applying = True
                batch, created = apply(station, operator, start, end, sources, options['apply'], options['reason'], decisions)
                result = {'batch': batch.pk, 'created': created, 'plan': batch.plan}
            else:
                plan, _, versions, _ = prepare(station, start, end, sources, options['reason'], decisions)
                coverage = Counter()
                findings = Counter()
                for version in versions.values():
                    for metric, detail in version['metrics'].items():
                        coverage[metric] += detail['value'] is not None
                    findings.update(item['category'] for item in version['findings'])
                result = {'digest': digest(plan), 'plan': plan, 'validation': {
                    'available_product_days': dict(coverage),
                    'product_findings': dict(findings),
                    'calendar_product_days': 2 * ((end - start).days + 1),
                }}
        except (OSError, ValueError, KeyError, IndexError, AttributeError, BadZipFile, ParseError, Http404) as exc:
            if options['apply'] is not None and not applying:
                audit_event(uuid4(), context_id(str(options['station'])), context_id(str(options['operator'])), '', options['apply'],
                            'rejected', failure_category='input')
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, indent=2))
