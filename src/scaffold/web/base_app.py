import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from functools import wraps
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, Concatenate, Final, Protocol, cast, runtime_checkable

from flask.sansio.blueprints import Blueprint as SansioBlueprint  # type: ignore
from flask.templating import Environment
from hypercorn.typing import ASGIFramework
from quart import (
    Blueprint,
    Quart,
    Request,
    Response,
    ResponseReturnValue,
    Websocket,
    abort,
    g,
    request,
    send_from_directory,  # type: ignore
    websocket,
)
from quart.ctx import AppContext, RequestContext
from quart.sessions import SessionInterface
from quart.testing import QuartClient
from quart.typing import (
    AfterRequestCallable,
    AfterServingCallable,
    BeforeRequestCallable,
    BeforeServingCallable,
    TemplateContextProcessorCallable,
    WhileServingCallable,
)

from .assets import Assets
from .base_controller import BaseController

ONE_YEAR_IN_SECONDS = 31_536_000
INTERNAL_SERVER_ERROR: Final = ("Internal Server Error", 500)

logger = logging.getLogger(__name__)


@runtime_checkable
class RouteFunction(Protocol):
    route: tuple[str, dict[str, Any]]


@runtime_checkable
class ErrorHandlerCallbackFunction(Protocol):
    is_error_handler: bool
    error_handler_exception: type[Exception]


@runtime_checkable
class BeforeServingCallbackFunction(Protocol):
    is_before_serving_callback: bool


@runtime_checkable
class AfterServingCallbackFunction(Protocol):
    is_after_serving_callback: bool


@runtime_checkable
class WhileServingCallbackFunction(Protocol):
    is_while_serving_callback: bool


@runtime_checkable
class BeforeRequestCallbackFunction(Protocol):
    is_before_request_callback: bool


@runtime_checkable
class AfterRequestCallbackFunction(Protocol):
    is_after_request_callback: bool


@runtime_checkable
class BeforeWebSocketCallbackFunction(Protocol):
    is_before_websocket_callback: bool


@runtime_checkable
class AfterWebSocketCallbackFunction(Protocol):
    is_after_websocket_callback: bool


@runtime_checkable
class TemplateContextProcessorFunction(Protocol):
    is_template_context_processor: bool


class Extension(Protocol):
    def init_app(self, app: "BaseWebApp") -> None: ...


class BaseWebApp:
    def __init__(
        self,
        root_package_name: str,
        secret_key: bytes | None = None,
        server_name: str | None = None,
        propagate_exceptions: bool = False,
        serve_assets: bool = True,
        refresh_assets: bool = False,
        static_folder: str | Path | None = None,
    ) -> None:
        """
        `server_name` makes routes match that host only and is the host of URLs built
        outside of a request. Without it requests are accepted on any host.

        `serve_assets` can be turned off by an app that brings its own asset pipeline;
        the /assets route and the `assets` template variable are then left to the app.

        `refresh_assets` picks up changed files in the static folder without a restart.
        It is meant for development.

        `static_folder` defaults to the `static` folder of the root package.
        """
        self.__app = Quart(root_package_name)
        if static_folder is not None:
            self.__app.static_folder = str(static_folder)

        # TODO expose all config vars (https://flask.palletsprojects.com/en/stable/config/) through the constructor
        self.__app.config.update(  # type: ignore
            SECRET_KEY=secret_key,
            SERVER_NAME=server_name,
            PROPAGATE_EXCEPTIONS=propagate_exceptions,
        )

        # FIXME hotfix until https://github.com/pallets/quart/issues/383 gets fixed
        if propagate_exceptions:
            self.__app.testing = True

        self.__app.handle_request = self.__contain_request_errors(self.__app.handle_request)  # type: ignore[method-assign, assignment]

        self.__controller_factories: dict[
            type[BaseController],
            Callable[[], BaseController],
        ] = {}
        self.__endpoint_to_controller_class: dict[str, type[BaseController]] = {}

        # Assets will be initialized in setup
        self.__assets: Assets | None = None
        self.__refresh_assets = refresh_assets

        # First, so a health check never builds a controller or reaches routing.
        self.__app.before_request(self.__answer_health_check)
        self.__app.before_request(self.__create_request_controller_instance)
        self.__app.before_websocket(self.__create_websocket_controller_instance)

        self.__register_app_callbacks()
        if serve_assets:
            self.__setup_assets_serving()

        self.init()

    def init(self) -> None:
        pass

    def register_extension(self, extension: Extension) -> None:
        # extension.init_app(self.__app)
        extension.init_app(self)

    @property
    def config(self) -> MutableMapping[str, Any]:
        return self.__app.config

    @property
    def debug(self) -> bool:
        return self.__app.debug

    @debug.setter
    def debug(self, value: bool) -> None:
        self.__app.debug = value

    @property
    def session_interface(self) -> SessionInterface:
        """
        What opens the session of a request and saves it on the response.

        Quart's signed session cookie unless set. Set it in `init()` to keep sessions another
        way, e.g. under a cookie whose name and attributes depend on the host of the request.
        """
        return self.__app.session_interface

    @session_interface.setter
    def session_interface(self, value: SessionInterface) -> None:
        # Quart declares the attribute by its default, though it only calls SessionInterface's methods.
        self.__app.session_interface = cast("Any", value)

    @property
    def jinja_env(self) -> Environment:
        return self.__app.jinja_env

    def context_processor(
        self,
        context_processor_callable: TemplateContextProcessorCallable,
    ) -> None:
        self.__app.context_processor(context_processor_callable)

    def add_template_filter(self, template_filter: Callable[..., object], name: str | None = None) -> None:
        """Make a function available to templates as a filter, under its own name unless `name` is given."""
        self.__app.add_template_filter(template_filter, name)

    def add_template_global(self, value: object, name: str | None = None) -> None:
        """
        Make a function or a value available to every template.

        A function goes under its own name unless `name` is given. Any other value needs
        a `name`. Unlike what a context processor returns, a global is also there in
        macros imported from another template.
        """
        if name is None:
            name = getattr(value, "__name__", None)
        if name is None:
            message = "A template global that is not a function needs a name"
            raise ValueError(message)
        # Jinja infers the type of its globals from the default ones, which are all callables
        self.__app.jinja_env.globals[name] = value  # pyright: ignore[reportArgumentType]

    @property
    def static_folder(self) -> str | None:
        return self.__app.static_folder

    @property
    def assets(self) -> Assets:
        """The app's assets, for code that needs an asset's name or URL outside of a template."""
        return self.__get_assets()

    def app_context(self) -> AppContext:
        return self.__app.app_context()

    def test_client(self, *, use_cookies: bool = True) -> QuartClient:
        client = self.__app.test_client(use_cookies=use_cookies)
        # Only there to narrow the type: an app can't swap the test client class, since
        # the Quart app is not exposed
        if not isinstance(client, QuartClient):
            message = f"Expected Quart's own test client, got {type(client)!r}"
            raise TypeError(message)
        return client

    def before_serving(self, before_serving_callable: BeforeServingCallable) -> None:
        self.__app.before_serving(before_serving_callable)

    def after_serving(self, after_serving_callable: AfterServingCallable) -> None:
        self.__app.after_serving(after_serving_callable)

    def while_serving(self, while_serving_callable: WhileServingCallable) -> None:
        """
        Run a generator around serving: up to its yield at startup, the rest at shutdown.

        Useful for work that lives as long as the server, such as a background task
        started before the yield and cancelled after it.
        """
        self.__app.while_serving(while_serving_callable)

    def before_request(self, before_request_callable: BeforeRequestCallable) -> None:
        self.__app.before_request(before_request_callable)

    def after_request(self, after_request_callable: AfterRequestCallable) -> None:
        """Run a function on the response of every request, whichever controller served it."""
        self.__app.after_request(after_request_callable)

    def register_error_handler(
        self,
        exception: type[Exception] | int,
        error_handler_callable: Callable[..., ResponseReturnValue | Awaitable[ResponseReturnValue]],
    ) -> None:
        """Handle an exception type or HTTP status code for every controller."""
        self.__app.register_error_handler(exception, error_handler_callable)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]

    def add_url_rule(
        self,
        rule: str,
        view_func: Callable[..., ResponseReturnValue | Awaitable[ResponseReturnValue]],
        *,
        endpoint: str | None = None,
        **options: Any,  # noqa: ANN401
    ) -> None:
        """
        Serve a plain function at `rule`, outside of any controller.

        Controllers are the way to add routes to an app. This is for the odd route that
        has no controller to live in, such as one a test adds to observe a request.
        """
        self.__app.add_url_rule(rule, endpoint=endpoint, view_func=view_func, **options)  # pyright: ignore[reportArgumentType]

    def wrap_asgi_app(self, middleware: Callable[[ASGIFramework], ASGIFramework]) -> None:
        """
        Wrap the ASGI application in a middleware.

        Unlike wrapping the whole app from the outside, the test client goes through
        the middleware as well.
        """
        self.__app.asgi_app = middleware(self.__app.asgi_app)  # type: ignore[assignment, arg-type]

    def build_url(
        self,
        endpoint: str,
        *,
        server_name: str | None = None,
        scheme: str | None = None,
        **values: Any,  # noqa: ANN401
    ) -> str:
        """
        Build an absolute URL outside of a request, e.g. for a link in an email.

        The host is `server_name`, or the one the app was created with. Values that are
        not part of the route become query parameters.
        """
        host = cast(str | None, server_name or self.__app.config["SERVER_NAME"])  # pyright: ignore[reportUnknownMemberType]
        if host is None:
            error_message = "A server name is needed to build an absolute URL"
            raise RuntimeError(error_message)

        if scheme is None:
            scheme = "https" if self.__app.config["PREFER_SECURE_URLS"] else "http"  # pyright: ignore[reportUnknownMemberType]

        url_adapter = self.__app.url_map.bind(host, url_scheme=scheme)
        return url_adapter.build(endpoint, values, force_external=True)

    def test_request_context(
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> RequestContext:
        return self.__app.test_request_context(*args, **kwargs)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    def register_controllers(
        self,
        controller_factories: dict[type[BaseController], Callable[[], BaseController]],
    ) -> None:
        self.__controller_factories = controller_factories

        controller_parents = self.__get_controllers_dependency_graph()

        sorted_controller_classes = self.__get_topologically_sorted_controller_classes(
            controller_parents,
        )

        blueprints: dict[type[BaseController], Blueprint] = {}

        for controller_class in sorted_controller_classes:
            blueprint = self.__create_blueprint(controller_class)
            blueprints[controller_class] = blueprint

        for controller_class in sorted_controller_classes:
            blueprint = blueprints[controller_class]

            if controller_parents[controller_class]:
                for parent_controller_class in controller_parents[controller_class]:
                    parent_blueprint = blueprints[parent_controller_class]
                    parent_blueprint.register_blueprint(blueprint)

            else:
                self.__app.register_blueprint(blueprint)

        blueprint_to_full_names: dict[SansioBlueprint, list[str]] = defaultdict(list)

        for full_name, bp in self.__app.blueprints.items():
            blueprint_to_full_names[bp].append(full_name)

        for controller_class in sorted_controller_classes:
            blueprint = blueprints[controller_class]

            for full_name in blueprint_to_full_names[blueprint]:
                self.__endpoint_to_controller_class[full_name] = controller_class

    def __answer_health_check(self) -> ResponseReturnValue | None:
        """
        Answer /health on any Host, before routing gets a chance to reject it.

        A platform health check arrives with whatever Host the platform picks: one of
        several custom domains, any of which may be a subdomain, or the service's own
        internal name before any domain is verified. With SERVER_NAME set, a route only
        matches that host, so as a route this would 404 on all the others. Routing
        failures are raised at dispatch, after before_request hooks have run.
        """
        if request.path == "/health" and request.method in ("GET", "HEAD"):
            return "", 200
        return None

    def __create_request_controller_instance(self) -> None:
        self.__create_controller_instance(request)

    def __create_websocket_controller_instance(self) -> None:
        self.__create_controller_instance(websocket)

    def __create_controller_instance(
        self,
        request_or_websocket: Request | Websocket,
    ) -> None:
        if request_or_websocket.endpoint is not None:
            blueprint_full_name = request_or_websocket.endpoint.rsplit(".", maxsplit=1)[0]
            if blueprint_full_name in self.__endpoint_to_controller_class:
                controller_class = self.__endpoint_to_controller_class[blueprint_full_name]
                g.controller = self.__controller_factories[controller_class]()

    def __create_blueprint(
        self,
        controller_class: type[BaseController],
    ) -> Blueprint:
        blueprint = Blueprint(
            controller_class.name,
            __name__,
            url_prefix=controller_class.url_prefix,
            subdomain=controller_class.subdomain,
        )

        self.__register_controller_callbacks(blueprint, controller_class)

        self.__register_view_functions(blueprint, controller_class)

        return blueprint

    @staticmethod
    def __bind_controller[
        S,
        **P,
        R,
    ](
        func: Callable[Concatenate[S, P], R] | Callable[Concatenate[S, P], Awaitable[R]],
        *,
        without_controller: R | None = None,
    ) -> Callable[P, R] | Callable[P, Awaitable[R]]:
        """
        Bind a controller callback to the controller of the current request.

        `without_controller` is returned instead of calling the callback when the request has
        no controller. Error handlers need it: the controller is created in a before_request
        hook, so if its factory raises, the blueprint's error handlers run with no controller,
        and one that raised again would be called once more for the resulting 500.
        """

        def controller() -> S | None:
            if without_controller is None:
                return cast(S, g.controller)
            return cast(S | None, g.get("controller"))

        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                bound = controller()
                if bound is None:
                    return cast(R, without_controller)
                return await func(bound, *args, **kwargs)

            return async_wrapper

        @wraps(func)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            bound = controller()
            if bound is None:
                return cast(R, without_controller)
            return cast(R, func(bound, *args, **kwargs))

        return sync_wrapper

    def __contain_request_errors(
        self,
        handle_request: Callable[[Request], Awaitable[Any]],
    ) -> Callable[[Request], Awaitable[Any]]:
        """
        Answer an exception that escapes request handling with a bare 500.

        Such an exception reaches Quart's ASGI layer, which, depending on the Quart version,
        answers with its debug traceback page -- file paths, source and frame locals -- even
        outside debug mode. In debug and testing mode the exception still goes through, so
        the traceback stays visible where it is wanted.
        """

        @wraps(handle_request)
        async def wrapper(request: Request) -> Any:  # noqa: ANN401
            try:
                return await handle_request(request)
            except Exception:
                if self.__app.debug or self.__app.testing:
                    raise
                logger.exception("Unhandled exception on request %s %s", request.method, request.path)
                return Response(INTERNAL_SERVER_ERROR[0], status=INTERNAL_SERVER_ERROR[1])

        return wrapper

    def __register_view_functions(
        self,
        blueprint: Blueprint,
        controller_class: type[BaseController],
    ) -> None:
        for view_function_name, view_function in inspect.getmembers(
            controller_class,
            predicate=lambda member: inspect.isfunction(member) and isinstance(member, RouteFunction),  # pyright: ignore[reportUnnecessaryIsInstance]
        ):
            wrapped_view_function = self.__bind_controller(
                view_function,
            )

            routes: list[tuple[str, dict[str, Any]]] = getattr(view_function, "routes", [view_function.route])
            for rule, options in routes:
                blueprint.add_url_rule(
                    rule=rule,
                    endpoint=view_function_name,
                    view_func=wrapped_view_function,
                    **options,
                )

    def __register_app_callbacks(self) -> None:
        for _, method in inspect.getmembers(self, predicate=inspect.ismethod):
            # The marker attributes live on the function. isinstance against a runtime
            # checkable protocol looks attributes up statically since Python 3.12, so it
            # does not see them through the bound method.
            func = method.__func__
            if isinstance(func, BeforeServingCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                self.__app.before_serving(method)
            if isinstance(func, AfterServingCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                self.__app.after_serving(method)
            if isinstance(func, WhileServingCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                self.__app.while_serving(method)

    def __register_controller_callbacks(
        self,
        blueprint: Blueprint,
        controller_class: type[BaseController],
    ) -> None:
        for _, callback in inspect.getmembers(
            controller_class,
            predicate=inspect.isfunction,
        ):
            if isinstance(callback, BeforeRequestCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.before_request(self.__bind_controller(callback))

            if isinstance(callback, AfterRequestCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.after_request(self.__bind_controller(callback))

            if isinstance(callback, BeforeWebSocketCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.before_websocket(self.__bind_controller(callback))

            if isinstance(callback, AfterWebSocketCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.after_websocket(self.__bind_controller(callback))

            if isinstance(callback, TemplateContextProcessorFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.context_processor(self.__bind_controller(callback))

            if isinstance(callback, ErrorHandlerCallbackFunction):  # pyright: ignore[reportUnnecessaryIsInstance]
                blueprint.register_error_handler(
                    callback.error_handler_exception,
                    self.__bind_controller(callback, without_controller=INTERNAL_SERVER_ERROR),
                )

    @staticmethod
    def __get_topologically_sorted_controller_classes(
        controllers_dependency_graph: dict[
            type[BaseController],
            list[type[BaseController]],
        ],
    ) -> Sequence[type[BaseController]]:
        """
        Gets controllers in their topological order.
        """
        ts = TopologicalSorter(controllers_dependency_graph)

        try:
            return list(reversed(list(ts.static_order())))

        except CycleError as e:
            msg = "Cycle detected in controller inheritance hierarchy."
            raise ValueError(msg) from e

    def __get_controllers_dependency_graph(
        self,
    ) -> dict[type[BaseController], list[type[BaseController]]]:
        controllers_dependency_graph: dict[
            type[BaseController],
            list[type[BaseController]],
        ] = {}
        for controller_class in self.__controller_factories:
            parents = [
                base
                for base in controller_class.__bases__
                if issubclass(base, BaseController) and base != BaseController
            ]
            controllers_dependency_graph[controller_class] = parents
        return controllers_dependency_graph

    def __setup_assets_serving(self) -> None:
        """Set up asset serving functionality."""
        self.__app.before_serving(self.__setup_assets)
        self.__app.context_processor(self.__template_context)

        # Set up the blueprint for serving static files under '/assets'
        blueprint = Blueprint("assets", __name__)
        blueprint.add_url_rule(
            "/assets/<path:path>",
            "asset",
            self.__serve_assets,
        )
        self.__app.register_blueprint(blueprint)

    def __get_assets(self) -> Assets:
        if self.__assets is None:
            if self.__app.static_folder is None:
                error_message = "A static folder has to be set"
                raise RuntimeError(error_message)
            self.__assets = Assets(Path(self.__app.static_folder), auto_refresh=self.__refresh_assets)
        return self.__assets

    async def __setup_assets(self) -> None:
        """Read the static folder when the app starts serving, off the event loop."""
        await self.__get_assets().update_file_maps()

    async def __serve_assets(self, path: str) -> ResponseReturnValue:
        """Serve assets with hashed filenames."""
        assets = self.__get_assets()
        static_folder = assets.static_dir

        original_filename = assets.get_original_filename(path)

        try:
            is_file = (static_folder / original_filename).is_file()
        except OSError:
            # A name the file system cannot even look up, e.g. one that is too long
            is_file = False
        if not is_file:
            abort(404)

        # A hashed name never serves different content, so it can be cached for good.
        # A plain name has to be revalidated, because the file behind it can change.
        is_hashed = assets.is_hashed_filename(path)
        response = await send_from_directory(
            static_folder,
            original_filename,
            conditional=True,
            cache_timeout=ONE_YEAR_IN_SECONDS if is_hashed else 0,
        )
        response.headers["Cache-Control"] = (
            f"public, max-age={ONE_YEAR_IN_SECONDS}, immutable" if is_hashed else "public, max-age=0, must-revalidate"
        )
        return response

    def __template_context(self) -> dict[str, Any]:
        """Inject assets into template context."""
        return {"assets": self.__get_assets()}

    async def __call__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        return await self.__app(*args, **kwargs)
