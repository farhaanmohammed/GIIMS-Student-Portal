from django.urls import path

from apps.fees import views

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
    path("plans/<int:pk>/", views.FeePlanDetailView.as_view(), name="fee_plan_detail"),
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
]
