"""Sign MCP calls only to the configured regional AgentCore Gateway service."""

import asyncio
import re

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest


class GatewayAuth(httpx.Auth):
    requires_request_body = True

    def __init__(self, region: str):
        self.region = region
        self.session = boto3.Session(region_name=region)

    def _sign(self, request):
        domain = f".gateway.bedrock-agentcore.{self.region}.amazonaws.com"
        host = request.url.host
        if (request.url.scheme != "https" or request.url.port not in (443, None)
                or not host.endswith(domain) or not re.fullmatch(r"[a-z0-9-]+", host[:-len(domain)])
                or request.url.path != "/mcp" or request.url.query or request.url.userinfo):
            raise ValueError("Unexpected AWS Gateway endpoint for IAM authentication")
        credentials = self.session.get_credentials()
        if credentials is None:
            raise ValueError("Missing AWS credentials for Gateway invocation")
        aws_request = AWSRequest(method=request.method, url=str(request.url), data=request.content,
                                 headers=dict(request.headers))
        SigV4Auth(credentials.get_frozen_credentials(), "bedrock-agentcore", self.region).add_auth(aws_request)
        request.headers.update(dict(aws_request.headers))

    async def async_auth_flow(self, request):
        await request.aread()
        await asyncio.to_thread(self._sign, request)
        yield request
