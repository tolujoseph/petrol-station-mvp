#!/usr/bin/env python3
"""Stage the upgrade using the existing service secrets; never move live traffic."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

project = os.environ.get('GCP_PROJECT', 'project-297b4c36-ed50-4f5d-846')
region = os.environ.get('GCP_REGION', 'europe-west1')
service = os.environ.get('GCP_SERVICE', 'petrol-station-api')
bucket = os.environ['EVIDENCE_BUCKET']
base = ['gcloud', 'run', 'services', 'describe', service, '--project', project, '--region', region]
current = json.loads(subprocess.check_output(base + ['--format=json']))
container = current['spec']['template']['spec']['containers'][0]
env = {row['name']: row['value'] for row in container['env'] if 'value' in row}
env.update({
    'DJANGO_PRODUCTION': 'True', 'DJANGO_DEBUG': 'False',
    'DJANGO_EVIDENCE_BUCKET': bucket, 'DJANGO_EVIDENCE_HEALTH_OBJECT': '_health/sentinel',
    'DJANGO_CORS_ORIGINS': env.get('DJANGO_CORS_ALLOWED_ORIGINS', ''),
    'DJANGO_TRUST_PROXY_SSL_HEADER': 'true',
    # Cloud Run's container-facing local proxy ranges; verify HTTPS on the tagged revision.
    'SECURITY_TRUSTED_PROXIES': '169.254.0.0/16,127.0.0.0/8,::1/128',
})
with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as config:
    json.dump(env, config); config.flush()
    subprocess.run(['gcloud', 'run', 'deploy', service, '--project', project, '--region', region,
                    '--source', str(Path(__file__).resolve().parent.parent / 'backend'),
                    '--no-traffic', '--tag', 'owner-upgrade', '--env-vars-file', config.name,
                    '--startup-probe', 'httpGet.path=/health/live/,httpGet.port=8080,timeoutSeconds=5,periodSeconds=10,failureThreshold=10',
                    '--update-secrets', 'DATABASE_URL=petrol-station-database-url:latest,CLOUDINARY_URL=petrol-station-cloudinary-url:latest',
                    '--quiet'], check=True)
