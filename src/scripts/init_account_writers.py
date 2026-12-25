#!/usr/bin/env python3


import fire
from django.db import transaction
from django.db.models import Q
from tqdm import tqdm

from clist.models import Contest, Resource
from clist.utils import update_writers
from ranking.models import Account


def main(host=None):
    with transaction.atomic():
        # This rebuild touches every resource. Lock them before updating accounts.
        resources = Resource.objects.select_for_update(no_key=True).order_by("pk")
        list(resources.values_list("pk", flat=True))
        print(Account.objects.filter(~Q(n_writers=0)).update(n_writers=0))
        print(Contest.writers.through.objects.all().delete())
        qs = Contest.objects.filter(info__writers__isnull=False)
        for contest in tqdm(qs.iterator(), total=qs.count()):
            update_writers(contest)


def run(*args):
    fire.Fire(main, args)
