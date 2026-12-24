import re
from rest_framework import serializers

INDIAN_MOBILE_REGEX = re.compile(r'^[6-9]\d{9}$')
INDIAN_PIN_REGEX = re.compile(r'^[1-9]\d{5}$')


def normalize_indian_mobile(value):
    cleaned = re.sub(r'[\s\-().]+', '', str(value or '').strip())
    if cleaned.startswith('+91'):
        cleaned = cleaned[3:]
    elif cleaned.startswith('91') and len(cleaned) == 12:
        cleaned = cleaned[2:]
    elif cleaned.startswith('0') and len(cleaned) == 11:
        cleaned = cleaned[1:]

    if not INDIAN_MOBILE_REGEX.fullmatch(cleaned):
        raise serializers.ValidationError(
            'Enter a valid 10-digit Indian mobile number starting with 6, 7, 8, or 9.'
        )

    return cleaned


def validate_indian_pin_code(value):
    cleaned = str(value or '').strip()
    if not INDIAN_PIN_REGEX.fullmatch(cleaned):
        raise serializers.ValidationError(
            'Enter a valid 6-digit Indian PIN code.'
        )
    return cleaned
