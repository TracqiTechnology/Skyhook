"""Code a framework runs for another: a GenServer's handlers and Spring's event listeners."""
import tempfile
import unittest
from pathlib import Path

from skyhook.impact import diff_impact

from test_inheritance import _graph, _has, _line, _links

REGISTRY = (
    "defmodule Crew.Registry do\n"
    "  use GenServer\n\n"
    "  def list(x), do: GenServer.call(__MODULE__, {:list, x})\n"
    "  def count(pid), do: GenServer.call(pid, :count)\n"
    "  def put(x), do: GenServer.cast(__MODULE__, {:put, x})\n\n"
    "  def init(state) do\n"
    "    Process.send_after(self(), :tick, 1000)\n"
    "    {:ok, state}\n"
    "  end\n\n"
    "  def handle_call({:list, x}, _from, state), do: {:reply, x, state}\n"
    "  def handle_call(:count, _from, state), do: {:reply, 0, state}\n"
    "  def handle_cast({:put, x}, state), do: {:noreply, [x | state]}\n\n"
    "  def handle_info(:tick, state) do\n"
    "    {:noreply, state}\n"
    "  end\n"
    "end\n"
)
WEB = "defmodule Crew.Web do\n  alias Crew.Registry\n\n  def index(x), do: Registry.list(x)\nend\n"


def _callers(store, path: str, line: int):
    """``[(caller name, approximate)]`` of the symbol at a line, as the graph's walks see them."""
    [symbol] = store.symbols_at(path, [line], callable_first=True)
    return sorted((e["name"], e["approximate"]) for e in store.callers_of_ids([symbol["id"]]))


@unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
class GenServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _graph(self.root, {"lib/crew/registry.ex": REGISTRY, "lib/crew/web.ex": WEB})

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_call_reaches_the_clause_of_its_message(self):
        path = "lib/crew/registry.ex"
        self.assertEqual(_callers(self.store, path, _line(REGISTRY, "handle_call({:list")), [("list", False)])
        # Sent to a pid: the module that holds the handler is a guess.
        self.assertEqual(_callers(self.store, path, _line(REGISTRY, "handle_call(:count")), [("count", True)])
        self.assertEqual(_callers(self.store, path, _line(REGISTRY, "handle_cast(")), [("put", False)])

    def test_a_message_a_process_sends_itself_reaches_handle_info(self):
        self.assertEqual(_callers(self.store, "lib/crew/registry.ex", _line(REGISTRY, "handle_info(")), [("init", False)])

    def test_a_message_sent_to_a_module_by_name_reaches_its_clause(self):
        sender = "defmodule Crew.Sweeper do\n  def sweep, do: GenServer.cast(Crew.Registry, {:put, 1})\nend\n"
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/crew/registry.ex": REGISTRY, "lib/crew/sweeper.ex": sender})
            self.assertEqual(_callers(store, "lib/crew/registry.ex", _line(REGISTRY, "handle_cast(")),
                             [("put", False), ("sweep", False)])

    def test_a_message_to_an_unknown_process_is_its_own_modules_or_the_one_module_of_its_tag(self):
        ledger = ("defmodule Crew.Ledger do\n  use GenServer\n\n"
                  "  def refresh(server), do: GenServer.cast(server, :refresh)\n"
                  "  def handle_cast(:refresh, state), do: {:noreply, state}\n"
                  "  def handle_info(:tick, state), do: {:noreply, state}\nend\n")
        usage = ("defmodule Crew.Usage do\n  use GenServer\n\n"
                 "  def handle_cast(:refresh, state), do: {:noreply, state}\n"
                 "  def handle_info(:tick, state), do: {:noreply, state}\n"
                 "  def handle_info(:sweep, state), do: {:noreply, state}\nend\n")
        poke = "defmodule Crew.Poke do\n  def poke(pid), do: send(pid, :tick)\n  def sweep(pid), do: send(pid, :sweep)\nend\n"
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/ledger.ex": ledger, "lib/usage.ex": usage, "lib/poke.ex": poke})
            self.assertEqual(_links(store, "message"), {
                ("Crew.Ledger.refresh", "Crew.Ledger.handle_cast"),  # not Crew.Usage's
                ("Crew.Poke.sweep", "Crew.Usage.handle_info"),  # the one module with a :sweep clause
            })  # and :tick, which two modules take, is nobody's for sure

    def test_a_piped_call_and_send_reach_their_clauses(self):
        store_ex = (
            "defmodule Crew.Store do\n  use GenServer\n\n"
            "  def append(server, attrs), do: server |> GenServer.call({:append_event, attrs}, @call_timeout)\n"
            "  def poke(pid), do: pid |> send(:tick)\n"
            "  def get(server), do: server |> GenServer.call(:get, :infinity)\n\n"
            "  def handle_call({:append_event, attrs}, _from, state), do: {:reply, attrs, state}\n"
            "  def handle_call(:get, _from, state), do: {:reply, state, state}\n"
            "  def handle_call(:infinity, _from, state), do: {:reply, :never, state}\n"
            "  def handle_info(:tick, state), do: {:noreply, state}\nend\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/crew/store.ex": store_ex})
            self.assertEqual(_links(store, "message"), {("Crew.Store.append", "Crew.Store.handle_call"),
                                                        ("Crew.Store.poke", "Crew.Store.handle_info"),
                                                        ("Crew.Store.get", "Crew.Store.handle_call")})
            # The timeout of a piped call is no message: `get` reaches the `:get` clause alone.
            clauses = store.conn.execute(
                "SELECT t.pattern FROM links l JOIN symbols s ON s.id=l.src_symbol_id JOIN symbols t ON t.id=l.dst_symbol_id "
                "WHERE l.kind='message' AND s.name='get'").fetchall()
            self.assertEqual([r[0] for r in clauses], ["get"])

    def test_a_tag_is_its_atom_or_its_tuple_and_a_bound_pattern_keeps_it(self):
        cache = (
            "defmodule Crew.Cache do\n  use GenServer\n\n"
            "  def clear, do: GenServer.call(__MODULE__, :clear)\n"
            "  def clear(key), do: GenServer.call(__MODULE__, {:clear, key})\n"
            "  def get(key), do: GenServer.call(__MODULE__, {:get, # one entry\n key})\n\n"
            "  def handle_call(:clear, _from, state), do: {:reply, :ok, %{}}\n"
            "  def handle_call({:clear, key}, _from, state), do: {:reply, :ok, Map.delete(state, key)}\n"
            "  def handle_call({:get, _} = request, _from, state), do: {:reply, request, state}\n"
            "end\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/crew/cache.ex": cache})
            rows = store.conn.execute(
                "SELECT s.name, s.start_line, t.start_line FROM links l JOIN symbols s ON s.id=l.src_symbol_id "
                "JOIN symbols t ON t.id=l.dst_symbol_id WHERE l.kind='message' ORDER BY s.start_line").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("clear", 4, 9), ("clear", 5, 10), ("get", 6, 11)])

    def test_a_clause_that_takes_any_message_takes_those_no_other_clause_does(self):
        worker = (
            "defmodule Crew.Worker do\n  use GenServer\n\n"
            "  def run, do: GenServer.cast(__MODULE__, {:run, 1})\n"
            "  def other, do: GenServer.cast(__MODULE__, {:other, 1})\n\n"
            "  def handle_cast({:run, n}, state), do: {:noreply, [n | state]}\n"
            "  def handle_cast(message, state), do: {:noreply, [message | state]}\nend\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/crew/worker.ex": worker})
            rows = store.conn.execute(
                "SELECT s.name, t.start_line FROM links l JOIN symbols s ON s.id=l.src_symbol_id "
                "JOIN symbols t ON t.id=l.dst_symbol_id WHERE l.kind='message' ORDER BY s.name").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("other", 8), ("run", 7)])

    def test_a_change_to_a_handler_reaches_the_callers_of_its_client_function(self):
        impact = diff_impact(self.store, {"lib/crew/registry.ex": [_line(REGISTRY, "handle_call({:list")]}, self.root)
        self.assertEqual([(c["path"], c["name"]) for c in impact["callers"]], [("lib/crew/web.ex", "index")])


ORDER_SERVICE = (
    "package shop.order\n\n"
    "import org.springframework.context.ApplicationEventPublisher\n\n"
    "class OrderService(private val events: ApplicationEventPublisher) {\n"
    "    fun place(id: String) {\n"
    "        events.publishEvent(OrderPlaced(id))\n"
    "    }\n"
    "}\n"
)
ORDER_PLACED = "package shop.order\n\nopen class OrderEvent\n\nclass OrderPlaced(val id: String) : OrderEvent()\n"
MAILER = (
    "package shop.mail\n\n"
    "import org.springframework.context.event.EventListener\n"
    "import org.springframework.transaction.event.TransactionalEventListener\n"
    "import shop.order.OrderEvent\n"
    "import shop.order.OrderPlaced\n\n"
    "class Mailer {\n"
    "    @EventListener\n"
    "    fun onOrderPlaced(event: OrderPlaced) {\n"
    "        println(event)\n"
    "    }\n\n"
    "    @TransactionalEventListener\n"
    "    fun onAnyOrder(event: OrderEvent) {\n"
    "        println(event)\n"
    "    }\n\n"
    "    fun unrelated(event: OrderPlaced) {}\n"
    "}\n"
)
AUDIT = (
    "package shop.audit;\n\n"
    "import org.springframework.context.event.EventListener;\n"
    "import shop.order.OrderPlaced;\n\n"
    "public class Audit {\n"
    "    @EventListener\n"
    "    public void record(OrderPlaced event) {}\n"
    "}\n"
)
REFUND = (
    "package shop.order;\n\n"
    "public class Refunds {\n"
    "    private final org.springframework.context.ApplicationEventPublisher publisher;\n"
    "    public void refund(String id) {\n"
    "        publisher.publishEvent(new OrderPlaced(id));\n"
    "    }\n"
    "}\n"
)


@unittest.skipUnless(_has("Kotlin") and _has("Java"), "kotlin and java grammars not installed")
class SpringEventTests(unittest.TestCase):
    def test_a_published_event_reaches_the_listeners_of_it_and_of_its_supertypes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {
                "src/main/kotlin/shop/order/OrderService.kt": ORDER_SERVICE,
                "src/main/kotlin/shop/order/OrderPlaced.kt": ORDER_PLACED,
                "src/main/kotlin/shop/mail/Mailer.kt": MAILER,
                "src/main/java/shop/audit/Audit.java": AUDIT,
                "src/main/java/shop/order/Refunds.java": REFUND,
            })
            self.assertEqual(_links(store, "event"), {
                ("OrderService.place", "Mailer.onOrderPlaced"),
                ("OrderService.place", "Mailer.onAnyOrder"),
                ("OrderService.place", "Audit.record"),
                ("Refunds.refund", "Mailer.onOrderPlaced"),
                ("Refunds.refund", "Mailer.onAnyOrder"),
                ("Refunds.refund", "Audit.record"),
            })
            impact = diff_impact(store, {"src/main/kotlin/shop/mail/Mailer.kt": [_line(MAILER, "println(event)")]}, root)
            self.assertEqual(
                [(c["path"], c["name"]) for c in impact["callers"]],
                [("src/main/java/shop/order/Refunds.java", "refund"), ("src/main/kotlin/shop/order/OrderService.kt", "place")],
            )

    def test_a_listener_of_an_event_two_supertypes_up_takes_it(self):
        events = ("package shop.order\n\nopen class DomainEvent\n\nopen class OrderEvent : DomainEvent()\n\n"
                  "class OrderPlaced(val id: String) : OrderEvent()\n")
        audit = ("package shop.audit\n\nimport org.springframework.context.event.EventListener\n"
                 "import shop.order.DomainEvent\n\nclass Audit {\n    @EventListener\n"
                 "    fun onAny(event: DomainEvent) {\n        println(event)\n    }\n}\n")
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"src/main/kotlin/shop/order/OrderService.kt": ORDER_SERVICE,
                                       "src/main/kotlin/shop/order/Events.kt": events,
                                       "src/main/kotlin/shop/audit/Audit.kt": audit})
            self.assertEqual(_callers(store, "src/main/kotlin/shop/audit/Audit.kt", _line(audit, "println")), [("place", False)])

    def test_an_event_published_as_a_variable_or_named_in_full_and_a_listener_that_names_its_event(self):
        service = (
            "package shop.order\n\n"
            "class OrderService(private val events: ApplicationEventPublisher) {\n"
            "    fun announce(event: OrderPlaced) {\n"
            "        events.publishEvent(event)\n"
            "    }\n\n"
            "    fun place(id: String) {\n"
            "        val placed = OrderPlaced(id)\n"
            "        events.publishEvent(placed)\n"
            "    }\n\n"
            "    fun placeInFull(id: String) {\n"
            "        events.publishEvent(shop.order.OrderPlaced(id))\n"
            "    }\n"
            "}\n"
        )
        refunds = (
            "package shop.order;\n\npublic class Refunds {\n"
            "    public void refund(String id) {\n"
            "        publisher.publishEvent(new shop.order.OrderPlaced(id));\n"
            "    }\n}\n"
        )
        listener = (
            "package shop.mail\n\n"
            "class Bell {\n"
            "    @EventListener(OrderPlaced::class)\n"
            "    fun ring() {}\n"
            "}\n"
        )
        audit = (
            "package shop.audit;\n\npublic class Ledger {\n"
            "    @EventListener(OrderPlaced.class)\n"
            "    public void note() {}\n}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {
                "src/main/kotlin/shop/order/OrderService.kt": service,
                "src/main/kotlin/shop/order/OrderPlaced.kt": ORDER_PLACED,
                "src/main/kotlin/shop/mail/Bell.kt": listener,
                "src/main/java/shop/audit/Ledger.java": audit,
                "src/main/java/shop/order/Refunds.java": refunds,
            })
            senders = ("OrderService.announce", "OrderService.place", "OrderService.placeInFull", "Refunds.refund")
            self.assertEqual(_links(store, "event"), {(s, l) for s in senders for l in ("Bell.ring", "Ledger.note")})


@unittest.skipUnless(_has("Kotlin") and _has("Java"), "kotlin and java grammars not installed")
class DaggerTests(unittest.TestCase):
    REPOSITORY = "package shop.data\n\ninterface Repository {\n    fun save(item: String)\n}\n"

    def _binds(self, path: str, module: str):
        files = {
            "src/main/kotlin/shop/data/Repository.kt": self.REPOSITORY,
            "src/main/kotlin/shop/data/Room.kt": "package shop.data\n\nclass Room : Repository {\n    override fun save(item: String) {}\n}\n",
            path: module,
        }
        with tempfile.TemporaryDirectory() as tmp:
            return _links(_graph(Path(tmp), files), "binds")

    def test_provides_and_binds_in_kotlin_and_java(self):
        modules = {
            "src/main/kotlin/shop/di/A.kt": "package shop.di\n\n@Module\nobject A {\n    @Provides\n    fun make(): Repository = Room()\n}\n",
            "src/main/kotlin/shop/di/B.kt": (
                "package shop.di\n\n@Module\nobject B {\n    @Provides\n    fun make(): Repository {\n        return Room()\n    }\n}\n"),
            "src/main/kotlin/shop/di/C.kt": (
                "package shop.di\n\n@Module\nobject C {\n    @Provides\n    fun make(impl: Room): Repository = impl\n}\n"),
            "src/main/java/shop/di/D.java": (
                "package shop.di;\n\n@Module\npublic abstract class D {\n    @Binds\n    abstract Repository bind(Room impl);\n}\n"),
            "src/main/java/shop/di/E.java": (
                "package shop.di;\n\n@Module\npublic class E {\n    @Provides\n"
                "    static Repository make() {\n        return new Room();\n    }\n}\n"),
        }
        for path, module in modules.items():
            self.assertEqual(self._binds(path, module), {("Room", "Repository")}, path)


if __name__ == "__main__":
    unittest.main()
