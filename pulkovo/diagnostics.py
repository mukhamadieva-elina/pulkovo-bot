"""Persist error metadata without exception messages, prompts or credentials."""

import json
import logging
from pathlib import Path
import traceback


def error_origin(exc):
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        return f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}'
    return None


def record_processing_error(db, request, exc, stage):
    details = {'stage': stage, 'type': type(exc).__name__}
    if origin := error_origin(exc):
        details['location'] = origin
    for key in ('code', 'stage', 'http_status', 'validation_origin', 'validation_type'):
        value = getattr(exc, key, None)
        if value is not None:
            details['ai_' + key] = value
    encoded = json.dumps(details, ensure_ascii=False)
    db.execute('UPDATE requests SET error=? WHERE id=?', (encoded, request['id']))
    logging.getLogger(__name__).error('Request %s processing failure: %s', request['id'], encoded)
