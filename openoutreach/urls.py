# openoutreach/urls.py
"""Root URL configuration for the Tec Tha AI Sales Development Platform."""
from django.urls import path
from openoutreach.intelligence import views

urlpatterns = [
    path("", views.overview_dashboard, name="overview"),
    path("discovery/", views.discovery_view, name="discovery"),
    path("research/", views.research_view, name="research"),
    path("leads/", views.qualified_leads_view, name="qualified_leads"),
    path("leads/<int:lead_id>/timeline/", views.lead_timeline_view, name="lead_timeline"),
    path("decision-makers/", views.decision_makers_view, name="decision_makers"),
    path("outreach/", views.email_outreach_view, name="email_outreach"),
    path("calling/", views.calling_workspace_view, name="calling_workspace"),
    path("followups/", views.followups_view, name="followups"),
    path("audit/", views.audit_logs_view, name="audit_logs"),
    path("settings/", views.settings_integrations_view, name="settings"),
]
