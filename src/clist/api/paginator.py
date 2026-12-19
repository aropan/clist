import json

from django.core.exceptions import EmptyResultSet
from django.db import connection
from tastypie.paginator import Paginator

from clist.api.common import parse_boolean


class EstimatedCountPaginator(Paginator):
    def __init__(self, request_data, *args, **kwargs):
        self.return_total_count = parse_boolean("total_count", request_data.get("total_count"))
        super().__init__(request_data, *args, **kwargs)

    def get_next(self, limit, offset, count):
        # The parent method needs an int which is higher than "limit + offset"
        # to return a url. Setting it to an unreasonably large value, so that
        # the parent method will always return the url.
        count = 2**64
        return super().get_next(limit, offset, count)

    def get_count(self):
        if not self.return_total_count:
            return None
        return super().get_count()

    def get_estimated_count(self):
        """Get the estimated count by using the database query planner."""
        # If you do not have PostgreSQL as your DB backend, alter this method
        # accordingly.
        return self._get_postgres_estimated_count()

    def _get_postgres_estimated_count(self):
        query = self.objects.all().query
        query.clear_limits()
        try:
            sql, params = query.sql_with_params()
        except EmptyResultSet:
            return 0

        # Fetch the estimated rowcount from EXPLAIN json output.
        with connection.cursor() as cursor:
            cursor.execute(f"explain (format json) {sql}", params)
            explain = cursor.fetchone()[0]
        # Database adapters may return JSON as text.
        if isinstance(explain, str):
            explain = json.loads(explain)
        rows = explain[0]["Plan"]["Plan Rows"]
        return rows

    def page(self):
        data = super().page()
        data["meta"]["estimated_count"] = self.get_estimated_count()
        if not data[self.collection_name]:
            data["meta"]["next"] = None
        return data
