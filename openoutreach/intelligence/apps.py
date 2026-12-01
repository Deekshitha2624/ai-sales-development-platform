# openoutreach/intelligence/apps.py
"""App configuration for the OpenOutreach Intelligence extension layer."""
from django.apps import AppConfig


class IntelligenceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "openoutreach.intelligence"
    label = "openoutreach_intelligence"
    verbose_name = "Lead Intelligence & Evidence"
