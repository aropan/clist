from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from true_coders.models import Coder


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    MIDDLEWARE=[m for m in settings.MIDDLEWARE if m != "pyclist.middleware.DebugPermissionOnlyMiddleware"],
)
class CoderApiTest(TestCase):
    def test_list_serializes_coders_with_missing_fields(self):
        user = get_user_model().objects.create_user(username="api-reader")
        coder = Coder.objects.create(user=user, username=user.username, country=None)
        virtual_coder = Coder.objects.create(username="api-virtual", is_virtual=True, country="PL")
        self.client.force_login(user)

        for version in (2, 3, 4):
            with self.subTest(version=version):
                response = self.client.get(f"/api/v{version}/coder/")
                assert response.status_code == 200, (response.status_code, response.content)
                profiles = {profile["id"]: profile for profile in response.json()["objects"]}
                assert profiles[coder.pk]["country"] is None
                virtual_profile = profiles[virtual_coder.pk]
                assert virtual_profile["country"] == "PL"
                if version == 2:
                    assert virtual_profile["first_name"] is None
                    assert virtual_profile["last_name"] is None
                else:
                    assert virtual_profile["display_name"] is None
                    schema = self.client.get(f"/api/v{version}/doc/schema/coder/")
                    assert schema.status_code == 200, (schema.status_code, schema.content)
                    properties = schema.json()["models"]["coder"]["properties"]
                    assert properties["display_name"]["required"] is False
