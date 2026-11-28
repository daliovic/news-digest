"""Radio episode: script, TTS per section, join, mix."""

import re

# A section id of a radio script: a plan id (`intro`, an area id, ...) or merged ids joined by "+".
SECTION_ID = re.compile(r"^[a-z0-9-]{1,40}(\+[a-z0-9-]{1,40}){0,9}$")


class RadioError(Exception):
    """The radio job cannot go on: no digest, a version 1 digest, a broken script.json, a bad section, no ffmpeg."""
