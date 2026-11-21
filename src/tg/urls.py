from django.urls import path
from django.views.decorators.csrf import csrf_exempt

from pyclist.paths import TELEGRAM_INCOMING_ROUTE
from tg import views

app_name = "telegram"

urlpatterns = [
    path("me/", views.me, name="me"),
    path("unlink/", views.unlink, name="unlink"),
    path(TELEGRAM_INCOMING_ROUTE, csrf_exempt(views.Incoming.as_view()), name="incoming"),
]
