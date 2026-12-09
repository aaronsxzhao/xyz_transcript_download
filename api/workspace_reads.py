"""Optional read projections support application and database rollout in either order."""


def read_projection(client, name: str, params: dict):
    from postgrest.exceptions import APIError

    try:
        return client.rpc(name, params).execute().data
    except APIError as error:
        # Old schema or a pending schema-cache reload. Real query errors surface.
        if error.code != "PGRST202":
            raise
        return None
