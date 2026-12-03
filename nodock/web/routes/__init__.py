"""Route groups bound to one application instance."""

from nodock.web.routes.helpers import RouteHelpers
from nodock.web.routes.auth import AuthRoutes, ROUTES as AUTH_ROUTES
from nodock.web.routes.app_create import AppCreateRoutes, ROUTES as APP_CREATE_ROUTES
from nodock.web.routes.apps import AppRoutes, ROUTES as APPS_ROUTES
from nodock.web.routes.files import FileRoutes, ROUTES as FILES_ROUTES
from nodock.web.routes.config import ConfigRoutes, ROUTES as CONFIG_ROUTES
from nodock.web.routes.deploy import DeployRoutes, ROUTES as DEPLOY_ROUTES
from nodock.web.routes.lifecycle import LifecycleRoutes, ROUTES as LIFECYCLE_ROUTES
from nodock.web.routes.logs import LogRoutes, ROUTES as LOGS_ROUTES
from nodock.web.routes.settings import SettingsRoutes, ROUTES as SETTINGS_ROUTES
from nodock.web.routes.runtimes import RuntimeRoutes, ROUTES as RUNTIMES_ROUTES
from nodock.web.routes.jobs import JobRoutes, ROUTES as JOBS_ROUTES
from nodock.web.routes.tools import ToolRoutes, ROUTES as TOOLS_ROUTES
from nodock.web.routes.publish import PublishRoutes, ROUTES as PUBLISH_ROUTES
from nodock.web.routes.github import GitHubRoutes, ROUTES as GITHUB_ROUTES


class WebRoutes(
    RouteHelpers,
    AuthRoutes,
    AppCreateRoutes,
    AppRoutes,
    FileRoutes,
    ConfigRoutes,
    DeployRoutes,
    LifecycleRoutes,
    LogRoutes,
    SettingsRoutes,
    RuntimeRoutes,
    JobRoutes,
    ToolRoutes,
    PublishRoutes,
    GitHubRoutes,
):
    pass


ROUTE_GROUPS = (
    AUTH_ROUTES,
    APP_CREATE_ROUTES,  # before APPS_ROUTES: /apps/new must win over /apps/{name}
    APPS_ROUTES,
    FILES_ROUTES,
    CONFIG_ROUTES,
    DEPLOY_ROUTES,
    LIFECYCLE_ROUTES,
    LOGS_ROUTES,
    SETTINGS_ROUTES,
    RUNTIMES_ROUTES,
    JOBS_ROUTES,
    TOOLS_ROUTES,
    PUBLISH_ROUTES,
    GITHUB_ROUTES,
)
