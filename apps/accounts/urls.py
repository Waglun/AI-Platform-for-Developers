from django.urls import path
from . import views

urlpatterns = [
    path("clients/new/", views.client_create, name="realtor-client-create"),
    path("clients/<int:pk>/book/", views.booking_create, name="realtor-book"),
    path("bookings/<int:pk>/cancel/", views.booking_cancel, name="realtor-book-cancel"),
    path("", views.cabinet, name="realtor-home"),
    path("clients/<int:pk>/", views.client_detail, name="realtor-client"),
    path("api/clients/", views.clients_api, name="realtor-clients-api"),
    path("api/clients/<int:pk>/", views.clients_api, name="realtor-client-api"),
    path("materials/<int:pk>/download/", views.download, name="realtor-material"),
    path("disputes/", views.disputes, name="realtor-disputes"),
]
