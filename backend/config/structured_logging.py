"""Minimal structured operational logs; exception messages and payloads are omitted."""
import json
import logging
from datetime import datetime, timezone
from .request_context import request_id


class SafeJsonFormatter(logging.Formatter):
    def format(self, record):
        data={'timestamp':datetime.fromtimestamp(record.created,timezone.utc).isoformat(),
              'severity':record.levelname,'logger':record.name,'message':record.getMessage()}
        correlation=request_id.get()
        if correlation: data['request_id']=str(correlation)
        if record.exc_info: data['error_type']=record.exc_info[0].__name__
        return json.dumps(data,ensure_ascii=True,separators=(',',':'))
