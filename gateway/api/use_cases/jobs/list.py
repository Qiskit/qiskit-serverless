"""This module contains the usecase get_jos"""

from typing import List

from django.contrib.auth.models import AbstractUser

from api.domain.exceptions.function_not_found_exception import FunctionNotFoundException
from core.enums.type_filter import TypeFilter
from core.model_managers.jobs import JobFilters
from core.models import Job, Program as Function


class JobsListUseCase:
    """Use case for retrieving user jobs with optional filtering and pagination."""

    def execute(self, user: AbstractUser, filters: JobFilters) -> tuple[List[Job], int]:
        """
        Retrieve user jobs with optional filters and pagination.

        Returns:
            tuple[list[Job], int]: (jobs, total_count)
        """
        # ensure function exists if filtered
        if filters.function:
            if filters.provider:
                function = Function.objects.get_function(filters.function, filters.provider)
            else:
                function = Function.objects.get_user_function(user, filters.function)
                # The title alone also matches a provider function with the same title, so keep only custom jobs.
                filters.filter = TypeFilter.SERVERLESS

            if not function:
                raise FunctionNotFoundException(function=filters.function)

        queryset, total = Job.objects.user_jobs_page(user=user, filters=filters)

        # The serializer reads program and compute_profile_fk on each row.
        return list(queryset.select_related("program", "compute_profile_fk")), total
