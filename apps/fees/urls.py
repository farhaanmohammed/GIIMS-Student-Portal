from django.urls import path

from apps.fees import reassignment_views, views

app_name = "fees"

urlpatterns = [
    path("structures/", views.FeeStructureListView.as_view(), name="fee_structure_list"),
    path("structures/new/", views.FeeStructureCreateView.as_view(), name="fee_structure_create"),
    path(
        "structures/<int:pk>/",
        views.FeeStructureDetailView.as_view(),
        name="fee_structure_detail",
    ),
    path(
        "structures/<int:pk>/edit/",
        views.FeeStructureUpdateView.as_view(),
        name="fee_structure_update",
    ),
    path(
        "structures/<int:pk>/toggle/",
        views.FeeStructureToggleView.as_view(),
        name="fee_structure_toggle",
    ),
    path(
        "structures/<int:pk>/assign-course/",
        views.FeeStructureAssignCourseView.as_view(),
        name="fee_structure_assign_course",
    ),
    path("plans/", views.FeePlanListView.as_view(), name="fee_plan_list"),
    path("plans/new/", views.FeePlanCreateView.as_view(), name="fee_plan_create"),
    path("plans/<int:pk>/", views.FeePlanDetailView.as_view(), name="fee_plan_detail"),
    path("plans/<int:pk>/edit/", views.FeePlanUpdateView.as_view(), name="fee_plan_update"),
    path("plans/<int:pk>/approve/", views.FeePlanApproveView.as_view(), name="fee_plan_approve"),
    path(
        "plans/<int:pk>/new-version/",
        views.FeePlanVersionView.as_view(),
        name="fee_plan_new_version",
    ),
    path("plans/<int:pk>/cancel/", views.FeePlanCancelView.as_view(), name="fee_plan_cancel"),
    path(
        "installments/<int:pk>/due-date/",
        views.InstallmentDueDateView.as_view(),
        name="installment_due_date",
    ),
    path(
        "due-date-requests/",
        views.DueDateRequestListView.as_view(),
        name="due_date_request_list",
    ),
    path(
        "due-date-requests/<int:pk>/decide/",
        views.DueDateRequestDecideView.as_view(),
        name="due_date_request_decide",
    ),
    path(
        "reassignments/",
        reassignment_views.FeeReassignmentListView.as_view(),
        name="reassignment_list",
    ),
    path(
        "reassignments/request/",
        reassignment_views.FeeReassignmentCreateView.as_view(),
        name="reassignment_request",
    ),
    path(
        "reassignments/<int:pk>/decide/",
        reassignment_views.FeeReassignmentDecideView.as_view(),
        name="reassignment_decide",
    ),
]
