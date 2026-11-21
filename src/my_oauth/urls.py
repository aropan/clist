from django.urls import path, re_path

from my_oauth import views
from pyclist.paths import LOGIN_PATH

app_name = "auth"

urlpatterns = [
    path(LOGIN_PATH.lstrip("/"), views.login, name="login"),
    re_path(r"^signup/$", views.signup, name="signup"),
    re_path(r"^logout/$", views.logout, name="logout"),
    re_path(r"^auth/services/dumpdata/$", views.services_dumpdata, name="services_dumpdata"),
    re_path(r"^oauth/([-a-z]+)/$", views.query, name="query"),
    re_path(r"^oauth/([-a-z]+)/unlink/$", views.unlink, name="unlink"),
    re_path(r"^oauth/([-a-z]+)/response/$", views.response, name="response"),
    re_path(r"^oauth/([-a-z]+)/refresh/$", views.refresh, name="refresh"),
    path("form/<uuid:uuid>/", views.form, name="form"),
    path("form/<uuid:uuid>/stats/", views.form_stats, name="form_stats"),
]
