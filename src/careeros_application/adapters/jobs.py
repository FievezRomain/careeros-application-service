from uuid import UUID

import httpx2
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from pydantic.alias_generators import to_camel

from careeros_application.application.drafts import DependencyUnavailable, NotFound


class Opportunity(BaseModel):
    model_config = ConfigDict(extra="ignore", alias_generator=to_camel)
    opportunity_id: UUID
    group_id: UUID


class HttpOwnedOpportunities:
    def __init__(self, client: httpx2.Client, base_url: str) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")

    def group_for_version(self, version_id: UUID, bearer: SecretStr, correlation_id: UUID) -> UUID:
        try:
            response = self._client.get(
                f"{self._base_url}/v1/jobs/{version_id}",
                headers={
                    "Authorization": f"Bearer {bearer.get_secret_value()}",
                    "X-Correlation-ID": str(correlation_id),
                },
                follow_redirects=False,
            )
            if response.status_code in {403, 404}:
                raise NotFound
            if response.status_code != 200:
                raise DependencyUnavailable
            opportunity = Opportunity.model_validate_json(response.content)
        except (httpx2.HTTPError, ValidationError):
            raise DependencyUnavailable from None
        if opportunity.opportunity_id != version_id:
            raise DependencyUnavailable
        return opportunity.group_id
