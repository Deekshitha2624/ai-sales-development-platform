# openoutreach/urls.py
"""Root URL configuration for dashboard and local server."""
from django.urls import path
from openoutreach.intelligence import views

urlpatterns = [
    path("", views.overview_dashboard, name="overview"),
    path("pipeline/start/", views.start_pipeline_view, name="start_pipeline"),
    path("pipeline/jobs/<int:job_id>/status.json", views.pipeline_job_status_view, name="pipeline_job_status"),
    path("discovery/", views.discovery_view, name="discovery"),
    path("research/", views.research_view, name="research"),
    path("leads/", views.qualified_leads_view, name="qualified_leads"),
    path("leads/<int:lead_id>/timeline/", views.lead_timeline_view, name="lead_timeline"),
    path("decision-makers/", views.decision_makers_view, name="decision_makers"),
    path("outreach/", views.email_outreach_page, name="email_outreach"),
    path("outreach/actions/", views.email_outreach_view, name="email_outreach_actions"),
    path("calling/", views.calling_workspace_page, name="calling_workspace"),
    path("calling/actions/", views.calling_workspace_view, name="calling_workspace_actions"),
    path("followups/", views.followups_page, name="followups"),
    path("followups/actions/", views.followups_view, name="followups_actions"),
    path("audit/", views.audit_logs_view, name="audit_logs"),
    path("settings/", views.settings_integrations_view, name="settings"),
]
