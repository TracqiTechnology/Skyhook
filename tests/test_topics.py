"""Message topics: the MQTT-style topics a file publishes and subscribes to (skyhook.endpoints)."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.astextract import extract_file
from skyhook.endpoints import TopicNames, normalize_topic


def _has(lang):
    return grammars.get_language(lang, "") is not None


def _anchors(name, lang, src, topics=None):
    fa = extract_file(name, lang, src.encode("utf-8"), topics)
    return [(e.role, e.path, e.enclosing) for e in fa.endpoints]


class NormalizeTopicTests(unittest.TestCase):
    def test_interpolations_become_one_placeholder_wherever_they_are(self):
        self.assertEqual(normalize_topic("\x00/vehicle/upsert"), "{}/vehicle/upsert")
        self.assertEqual(normalize_topic("group/\x00/location/\x00"), "group/{}/location/{}")
        self.assertEqual(normalize_topic("sync/catalog/engine"), "sync/catalog/engine")

    def test_mqtt_wildcards_are_kept(self):
        self.assertEqual(normalize_topic("sync/catalog/#"), "sync/catalog/#")
        self.assertEqual(normalize_topic("group/+/location/+"), "group/+/location/+")

    def test_a_shared_subscription_is_its_filter(self):
        self.assertEqual(normalize_topic("$share/workers/sync/catalog/#"), "sync/catalog/#")
        self.assertIsNone(normalize_topic("$share/workers"))

    def test_text_that_is_not_a_topic_is_rejected(self):
        for text in ("/api/bills", "https://example.com/hook", "vehicle", "a//b", "a/b/", "#/a",
                     "\x00/\x00", "+/#", "application/json", "image/png", "two words/x", "a/#/b"):
            self.assertIsNone(normalize_topic(text), repr(text))


class TopicMatchTests(unittest.TestCase):
    def test_segments_meet_one_by_one(self):
        from skyhook.wirelink import topic_match

        self.assertEqual(topic_match("sync/catalog/engine", "sync/catalog/engine"), (3, False))
        self.assertEqual(topic_match("sync/catalog/engine", "sync/catalog/#"), (2, False))
        self.assertEqual(topic_match("sync/catalog", "sync/catalog/#"), (2, False))
        self.assertEqual(topic_match("group/{}/location/{}", "group/+/location/+"), (2, True))
        self.assertEqual(topic_match("{}/vehicle/upsert", "{}/{}/upsert"), (1, True))
        self.assertEqual(topic_match("sync/catalog/engine", "sync/+/engine"), (2, False))

    def test_topics_that_cannot_meet_do_not(self):
        from skyhook.wirelink import topic_match

        self.assertIsNone(topic_match("a/b/c", "a/b"))  # no `#`: the subscription is shorter
        self.assertIsNone(topic_match("a/b", "a/b/c"))
        self.assertIsNone(topic_match("Sync/catalog/x", "sync/catalog/#"))  # case-sensitive
        self.assertIsNone(topic_match("{}/vehicle/upsert", "{}/#"))  # no literal in common
        self.assertIsNone(topic_match("sync/a/b", "sync/#/b"))  # `#` only last


class TopicNamesTests(unittest.TestCase):
    def test_the_first_name_that_matches_decides_publish_before_subscribe(self):
        names = TopicNames()
        self.assertEqual(names.role(["publish", "MqttClient"]), "publishes")
        self.assertEqual(names.role(["", "provideVehicleEventService", "MqttTopicRegistry"]), "subscribes")
        self.assertEqual(names.role(["MqttEventService"]), "subscribes")
        self.assertIsNone(names.role(["send", "VehicleService"]))

    def test_only_a_name_without_a_wildcard_is_sure(self):
        names = TopicNames()
        self.assertEqual(names.match("publish"), ("publishes", True))  # `publish*` matches it too
        self.assertEqual(names.match("publishAtLeastOnce"), ("publishes", False))
        self.assertEqual(names.match("MqttMessage"), ("subscribes", False))
        self.assertEqual(TopicNames(subscribe=("subscribe", "*scribe")).match("subscribe"), ("subscribes", True))
        self.assertEqual(names.match("send"), (None, False))

    def test_globs_are_case_sensitive(self):
        # `topic(userUid)` in a publisher is not a registry of subscriptions.
        self.assertIsNone(TopicNames().role(["topic", "AiFillProgressPublisher"]))


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinTopicTests(unittest.TestCase):
    def test_a_publish_with_a_companion_constant_is_a_topic_not_an_http_call(self):
        src = (
            "class VehicleService(private val client: SyncEventPublisher) {\n"
            "    fun onPostInsert(event: PostInsertEvent) {\n"
            "        val json = event.entity.toJson()\n"
            '        client.publish("${json.userUid}/$ENTITY_TYPE/upsert", gson.toJson(json).toByteArray())\n'
            '        http.get("/api/vehicles/${json.id}")\n'
            "    }\n"
            '    companion object { private const val ENTITY_TYPE = "vehicle" }\n'
            "}\n"
        )
        self.assertEqual(sorted(_anchors("VehicleService.kt", "Kotlin", src)), [
            ("called", "/api/vehicles/{}", "onPostInsert"),
            ("publishes", "{}/vehicle/upsert", "onPostInsert"),
        ])

    def test_a_topic_a_lambda_returns_belongs_to_the_call_it_is_passed_to(self):
        src = (
            "object VehicleDatabaseModule {\n"
            "    fun provideVehicleEventService(c: MqttController, a: Authorization): EventService {\n"
            '        return MqttEventService(c, a) { uid -> "$uid/vehicle/upsert" }\n'
            "    }\n"
            "    fun provideEngineService(c: MqttController, a: Authorization): EventService {\n"
            '        return MqttEventService(c, a) { _ -> "sync/catalog/engine" }\n'
            "    }\n"
            "}\n"
        )
        self.assertEqual(_anchors("VehicleDatabaseModule.kt", "Kotlin", src), [
            ("subscribes", "{}/vehicle/upsert", "provideVehicleEventService"),
            ("subscribes", "sync/catalog/engine", "provideEngineService"),
        ])

    def test_a_topic_constant_passed_by_name_is_published_at_the_call(self):
        src = (
            "class CatalogEngineSyncService(private val client: MqttClient) {\n"
            "    fun send(payload: ByteArray) { client.publish(TOPIC, payload) }\n"
            '    companion object { private const val TOPIC = "sync/catalog/engine" }\n'
            "}\n"
        )
        fa = extract_file("CatalogEngineSyncService.kt", "Kotlin", src.encode("utf-8"))
        self.assertEqual([(e.role, e.path, e.line) for e in fa.endpoints], [("publishes", "sync/catalog/engine", 2)])

    def test_requests_logs_and_paths_under_topic_named_symbols_are_no_topics(self):
        src = (
            "class MqttClient(private val api: Api) {\n"
            '    fun tag() = Log.d("Mqtt/Client", "connected")\n'
            '    fun cache() = File("cache/mqtt/state")\n'
            '    fun zone() = ZoneId.of("Europe/Paris")\n'
            '    fun topics() = api.safeGet("$base/api/topics")\n'
            "}\n"
        )
        self.assertEqual([a for a in _anchors("MqttClient.kt", "Kotlin", src) if a[0] in ("publishes", "subscribes")], [])
        # The request is still a call to its path.
        self.assertIn(("called", "/api/topics", "topics"), _anchors("MqttClient.kt", "Kotlin", src))

    def test_strings_that_only_look_like_topics_are_not_topics(self):
        src = (
            "class MqttSettings {\n"
            '    val contentType = "application/json"\n'
            '    fun hook() = publish("https://example.com/hooks/build")\n'
            "    fun events() = bus.subscribe { event -> handle(event) }\n"
            '    fun log(topic: String) = println("publish: dropping message for $topic/x")\n'
            "}\n"
            "class Feed(private val bus: EventBus) {\n"
            "    fun post(event: Event) = bus.publish(event)\n"
            '    fun label() = format("yyyy/MM/dd")\n'
            "}\n"
        )
        self.assertEqual([a for a in _anchors("Feed.kt", "Kotlin", src) if a[0] in ("publishes", "subscribes")], [])

    def test_an_http_call_in_a_function_named_publish_stays_an_http_call(self):
        src = (
            "class TrackReplaySharingApiClient(private val httpClient: HttpClient) {\n"
            "    suspend fun publish(sessionUuid: String): ReplayPublishResult =\n"
            '        httpClient.post("$baseUrl/track-sessions/$sessionUuid/sharing/publish") { }.body()\n'
            "}\n"
        )
        self.assertEqual(_anchors("TrackReplaySharingApiClient.kt", "Kotlin", src),
                         [("called", "/track-sessions/{}/sharing/publish", "publish")])

    def test_a_publish_that_takes_a_path_after_its_first_argument_publishes_no_topic(self):
        src = (
            "class OverlayVideoRecordService {\n"
            "    private fun publishToMediaStore(sourceFile: File): Uri? =\n"
            '        MediaStoreVideoPublisher(contentResolver).publish(sourceFile, "Movies/DragStar")\n'
            "    private fun save(file: File) = MediaStoreVideoPublisher(contentResolver).publish(file, RELATIVE_PATH)\n"
            '    companion object { private const val RELATIVE_PATH = "Movies/TrackStar" }\n'
            "}\n"
            "class Broker(private val client: MqttClient) {\n"
            '    fun send(payload: ByteArray) = client.publish(payload = payload, topic = "sync/catalog/engine")\n'
            "}\n"
        )
        self.assertEqual([a for a in _anchors("OverlayVideoRecordService.kt", "Kotlin", src) if a[0] == "publishes"],
                         [("publishes", "sync/catalog/engine", "send")])

    def test_a_local_topic_takes_its_role_from_the_call_that_sends_it(self):
        src = (
            "class LapLeaderboardMqttPublisher(private val client: SyncEventPublisher) {\n"
            "    fun onValidationComplete(event: LapValidationCompleteEvent) {\n"
            '        val topic = "${event.userUid}/leaderboard/validated"\n'
            "        val payload = gson.toJson(event)\n"
            "        client.publish(topic, payload.toByteArray())\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual(_anchors("LapLeaderboardMqttPublisher.kt", "Kotlin", src),
                         [("publishes", "{}/leaderboard/validated", "onValidationComplete")])

    def test_a_url_built_in_an_mqtt_class_is_no_topic(self):
        src = (
            "class MqttEndpointProvider(private val apiUrl: String) {\n"
            "    suspend fun refresh(): MqttEndpoint? {\n"
            "        val url = URL(\"${apiUrl.trimEnd('/')}/api/v1/client-config\")\n"
            "        return null\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([a for a in _anchors("MqttEndpointProvider.kt", "Kotlin", src)
                          if a[0] in ("publishes", "subscribes")], [])

    def test_a_message_built_for_a_publish_is_published(self):
        src = (
            "class GroupEvents(private val mqtt: MqttClient) {\n"
            '    fun send(p: ByteArray) = mqtt.publish(MqttMessage(topic = "group/a/event", payload = p))\n'
            '    fun sendFor(id: String, p: ByteArray) = mqtt.publish(MqttMessage("group/$id/event", p))\n'
            "}\n"
        )
        self.assertEqual(_anchors("GroupEvents.kt", "Kotlin", src), [
            ("publishes", "group/a/event", "send"),
            ("publishes", "group/{}/event", "sendFor"),
        ])

    def test_every_topic_in_a_registry_list_is_subscribed(self):
        src = (
            "class MqttTopicRegistry {\n"
            '    fun userTopics(uid: String) = listOf("$uid/vehicle/upsert", "$uid/trip/upsert", "$uid/fuel/upsert")\n'
            '    fun securityTopics(securityGroupId: String) = setOf("$securityGroupId/vehicle/upsert")\n'
            '    fun ghostTopics(ghostId: String, baseTopic: String) = setOf("${ghostId}/lap/upsert", "$baseTopic/lap/delete")\n'
            "}\n"
        )
        self.assertEqual([a[1] for a in _anchors("MqttTopicRegistry.kt", "Kotlin", src) if a[0] == "subscribes"], [
            "{}/vehicle/upsert", "{}/trip/upsert", "{}/fuel/upsert", "{}/vehicle/upsert", "{}/lap/upsert", "{}/lap/delete",
        ])

    def test_a_local_a_glob_named_call_takes_must_still_look_like_a_topic(self):
        src = (
            "class Forum(private val client: ForumClient) {\n"
            "    fun cached() {\n"
            '        val topic = "cache/state"\n'
            "        client.getTopic(topic)\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([a for a in _anchors("Forum.kt", "Kotlin", src) if a[0] in ("publishes", "subscribes")], [])

    def test_a_local_takes_no_role_from_a_call_in_another_function(self):
        src = (
            "class Relay(private val client: Broker) {\n"
            "    fun describe(): String {\n"
            '        val topic = "x/y/z"\n'
            "        return topic\n"
            "    }\n"
            "    fun send(topic: String) = client.publish(topic)\n"
            "}\n"
        )
        self.assertEqual([a for a in _anchors("Relay.kt", "Kotlin", src) if a[0] == "publishes"], [])

    def test_topics_in_a_list_a_subscribe_takes_are_subscribed(self):
        src = (
            "class Sync(private val c: Broker) {\n"
            '    fun start() = c.subscribe(listOf("sync/a/b", "sync/c/d"), 1)\n'
            '    fun more() = c.subscribe("x/one/a", "x/two/b")\n'
            "}\n"
        )
        self.assertEqual(_anchors("Sync.kt", "Kotlin", src), [
            ("subscribes", "sync/a/b", "start"),
            ("subscribes", "sync/c/d", "start"),
            ("subscribes", "x/one/a", "more"),
            ("subscribes", "x/two/b", "more"),
        ])

    def test_the_same_topic_in_methods_of_the_same_name_is_kept_for_each(self):
        src = (
            "class A(private val c: Broker) {\n"
            '    fun send() = c.publish("sync/a/b")\n'
            "}\n"
            "class B(private val c: Broker) {\n"
            '    fun send() = c.publish("sync/a/b")\n'
            "}\n"
        )
        fa = extract_file("AB.kt", "Kotlin", src.encode("utf-8"))
        self.assertEqual([(e.role, e.path, e.line) for e in fa.endpoints],
                         [("publishes", "sync/a/b", 2), ("publishes", "sync/a/b", 5)])

    def test_configured_names_decide_the_role(self):
        src = (
            "class DeliveryPublisher(private val mqtt: MqttClient) {\n"
            '    fun topic(uid: String) = "$uid/delivery/progress"\n'
            '    fun send(uid: String) = mqtt.publishAtLeastOnce("$uid/delivery/done", ByteArray(0))\n'
            "}\n"
        )
        # By default the call publishes (`publish*`, a guess: the call stays a call
        # to its path too), and `topic()` in the publisher class does not.
        self.assertEqual(_anchors("DeliveryPublisher.kt", "Kotlin", src), [
            ("called", "/delivery/done", "send"),
            ("publishes", "{}/delivery/done", "send"),
        ])
        self.assertEqual(_anchors("DeliveryPublisher.kt", "Kotlin", src, TopicNames(publish=("publish",))), [
            ("called", "/delivery/done", "send"),
        ])
        names = TopicNames(publish=("publish*", "*Publisher"), subscribe=())
        # A glob is a guess, so the call stays a call to its path as well.
        self.assertEqual(_anchors("DeliveryPublisher.kt", "Kotlin", src, names), [
            ("called", "/delivery/done", "send"),
            ("publishes", "{}/delivery/progress", "topic"),
            ("publishes", "{}/delivery/done", "send"),
        ])
        exact = TopicNames(publish=("publishAtLeastOnce", "*Publisher"), subscribe=())
        self.assertEqual(_anchors("DeliveryPublisher.kt", "Kotlin", src, exact), [
            ("publishes", "{}/delivery/progress", "topic"),
            ("publishes", "{}/delivery/done", "send"),
        ])


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class SwiftTopicTests(unittest.TestCase):
    def test_a_path_passed_to_a_request_in_a_function_named_publish_is_no_topic(self):
        src = (
            "struct TrackReplaySharingApiClient {\n"
            "    func publish(sessionId: UUID) async throws -> TrackReplayPublishResult {\n"
            '        try await request("POST", path: "track-sessions/\\(sessionId.uuidString)/sharing/publish", body: nil)\n'
            "    }\n"
            "}\n"
        )
        self.assertEqual([a for a in _anchors("TrackReplaySharingApiClient.swift", "Swift", src)
                          if a[0] in ("publishes", "subscribes")], [])

    def test_a_topic_labelled_to_or_built_into_a_subscription_is_taken(self):
        src = (
            "final class Sync {\n"
            "    func send(_ payload: Data) { mqtt.publish(payload, to: \"sync/a/b\") }\n"
            "    func listen() { client.subscribe(to: [MQTTSubscribeInfo(topicFilter: \"sync/c/#\", qos: .atLeastOnce)]) }\n"
            "}\n"
        )
        self.assertEqual(_anchors("Sync.swift", "Swift", src), [
            ("publishes", "sync/a/b", "send"),
            ("subscribes", "sync/c/#", "listen"),
        ])

    def test_a_registry_subscribes_to_the_topics_it_builds(self):
        src = (
            "public struct MqttTopicRegistry {\n"
            '    static let catalogTopic = "sync/catalog/#"\n'
            "    func topics(userUid: String) -> [String] {\n"
            "        var topics: [String] = []\n"
            "        for entityType in SyncEntityType.allCases {\n"
            '            topics.append("\\(userUid)/\\(entityType.rawValue)/upsert")\n'
            "        }\n"
            "        return topics\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([a for a in _anchors("MqttTopicRegistry.swift", "Swift", src) if a[0] == "subscribes"], [
            ("subscribes", "sync/catalog/#", "MqttTopicRegistry"),
            ("subscribes", "{}/{}/upsert", "topics"),
        ])


@unittest.skipUnless(_has("TypeScript"), "typescript grammar not installed")
class TypeScriptTopicTests(unittest.TestCase):
    def test_functions_named_for_topics_subscribe_to_what_they_return(self):
        src = (
            "export function userTopics(userUid: string): string[] {\n"
            "  return ENTITY_TYPES.flatMap((et) => [`${userUid}/${et}/upsert`, `${userUid}/${et}/delete`]);\n"
            "}\n"
            "export function notificationInboxTopic(userUid: string): string {\n"
            "  return `${userUid}/notification-inbox/upsert`;\n"
            "}\n"
            'export const allTopics = (uid: string) => [...userTopics(uid), "sync/catalog/#"];\n'
            "export async function load(id: string) { return fetch(`/api/bills/${id}`); }\n"
            "export function page(id: string) { return `bills/${id}/edit`; }\n"
        )
        self.assertEqual(_anchors("topics.ts", "TypeScript", src), [
            ("called", "/api/bills/{}", "load"),
            ("subscribes", "{}/{}/upsert", "userTopics"),
            ("subscribes", "{}/{}/delete", "userTopics"),
            ("subscribes", "{}/notification-inbox/upsert", "notificationInboxTopic"),
            ("subscribes", "sync/catalog/#", "allTopics"),
        ])

    def test_requests_for_topics_stay_http_calls(self):
        src = (
            "export function getTopics() { return apiFetch(`${API_URL}/topics`); }\n"
            "export function forumTopics() { return http.getAll('v1/forum/topics'); }\n"
            "export function topicUrl(id: string) { const url = `${BASE}/forum/topics/${id}`; return fetch(url); }\n"
            "export async function connectMqtt() { return import('mqtt/dist/mqtt'); }\n"
            "export function formatTopicDate(d: Date) { return dayjs.tz('America/New_York'); }\n"
            "export function forumTopicsLink() { return `${API_URL}/forum/topics/latest`; }\n"
            "export function forumTopicsIndex() { return `${BASE}/forum/topics/all`; }\n"
        )
        anchors = _anchors("forum.ts", "TypeScript", src)
        self.assertEqual([a for a in anchors if a[0] in ("publishes", "subscribes")], [])
        self.assertIn(("called", "/topics", "getTopics"), anchors)

    def test_a_guess_from_a_symbol_name_never_takes_away_an_http_call(self):
        src = "export function loadUserTopics(uid: string) { return client.load(`users/${uid}/topics/page`); }\n"
        anchors = _anchors("users.ts", "TypeScript", src)
        self.assertIn(("subscribes", "users/{}/topics/page", "loadUserTopics"), anchors)
        self.assertIn(("called", "/users/{}/topics/page", "loadUserTopics"), anchors)

    def test_a_call_a_glob_names_never_takes_away_an_http_call(self):
        src = (
            'export function create() { return api.createTopic("forum/topics/new"); }\n'
            "export function load(id: string) { return client.getTopic(`forum/topics/${id}`); }\n"
            "export function list(id: string) { return fetchTopics(`courses/${id}/topics`); }\n"
        )
        called = [a for a in _anchors("forum.ts", "TypeScript", src) if a[0] == "called"]
        self.assertEqual(called, [("called", "/forum/topics/new", "create"), ("called", "/forum/topics/{}", "load"),
                                  ("called", "/courses/{}/topics", "list")])

    def test_a_client_subscribe_call_names_its_topic(self):
        src = 'export function watch(client: Client, uid: string) { client.subscribe(`${uid}/vehicle/upsert`); }\n'
        self.assertEqual(_anchors("watch.ts", "TypeScript", src), [("subscribes", "{}/vehicle/upsert", "watch")])


def _git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class TopicConfigTests(unittest.TestCase):
    SRC = (
        "class DeliveryPublisher(private val mqtt: MqttClient) {\n"
        '    fun send(uid: String) = mqtt.emit("$uid/delivery/done", ByteArray(0))\n'
        "}\n"
    )

    def test_wire_topics_is_read_from_the_config(self):
        from skyhook.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_config(root).wire.topics.publish, ["publish", "publish*"])
            self.assertEqual(load_config(root).wire.topics.subscribe, ["subscribe", "*Topic*", "*Mqtt*"])
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text(
                "wire:\n  topics:\n    publish:\n      - publish*\n    subscribe: []\n", encoding="utf-8")
            topics = load_config(root).wire.topics
            self.assertEqual((topics.publish, topics.subscribe), (["publish*"], []))

    def test_a_graph_read_under_other_topic_names_is_rebuilt(self):
        from skyhook.config import load_config
        from skyhook.graphstore import GraphStore
        from skyhook.workspace import ensure_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git_repo(root)
            (root / "DeliveryPublisher.kt").write_text(self.SRC, encoding="utf-8")

            def topics():
                db, _changed = ensure_graph(root, load_config(root), root / ".skyhook")
                store = GraphStore(str(db), read_only=True)
                try:
                    return [(e["role"], e["path"]) for e in store.endpoints() if e["role"] in ("publishes", "subscribes")]
                finally:
                    store.close()

            self.assertEqual(topics(), [])
            (root / ".skyhook" / "config.yaml").write_text(
                "wire:\n  topics:\n    publish:\n      - emit\n", encoding="utf-8")
            self.assertEqual(topics(), [("publishes", "{}/delivery/done")])

    def test_the_hooks_leave_a_graph_read_under_other_topic_names_alone(self):
        from skyhook.cli import _hook_store
        from skyhook.config import load_config
        from skyhook.workspace import ensure_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git_repo(root)
            (root / "DeliveryPublisher.kt").write_text(self.SRC, encoding="utf-8")
            ensure_graph(root, load_config(root), root / ".skyhook")
            store = _hook_store(root)
            self.assertIsNotNone(store)
            store.close()
            (root / ".skyhook" / "config.yaml").write_text(
                "wire:\n  topics:\n    publish:\n      - emit\n", encoding="utf-8")
            self.assertIsNone(_hook_store(root))  # a hook never rebuilds; the next query does

    def test_graph_build_rereads_every_file_under_other_topic_names(self):
        from skyhook.cli import main
        from skyhook.graphstore import GraphStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git_repo(root)
            (root / "DeliveryPublisher.kt").write_text(self.SRC, encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["graph", "build", "--repo", str(root)]), 0)
                (root / ".skyhook" / "config.yaml").write_text(
                    "wire:\n  topics:\n    publish:\n      - emit\n", encoding="utf-8")
                self.assertEqual(main(["graph", "build", "--repo", str(root)]), 0)
            store = GraphStore(str(root / ".skyhook" / "graph.db"), read_only=True)
            try:
                self.assertEqual([e["path"] for e in store.endpoints("publishes")], ["{}/delivery/done"])
            finally:
                store.close()


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _commit_repo(root: Path, files) -> Path:
    root.mkdir(parents=True)
    _git(root, "init")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / ".gitignore").write_text(".skyhook/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "base")
    return root


def _write_files(root: Path, files) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


def _run(argv):
    from skyhook.cli import main

    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        code = main(argv)
    return code, out.getvalue()


PUBLISHER = {
    "src/main/kotlin/demo/vehicle/Vehicle.kt": (
        "package demo.vehicle\n\n"
        "class Vehicle(val uuid: String, val userUid: String, val nickname: String?)\n"
    ),
    "src/main/kotlin/demo/vehicle/VehicleJson.kt": (
        "package demo.vehicle\n\n"
        "data class VehicleJson(\n"
        "    val uuid: String,\n"
        "    val userUid: String,\n"
        "    val nickname: String?,\n"
        ")\n"
    ),
    "src/main/kotlin/demo/vehicle/VehicleMapper.kt": (
        "package demo.vehicle\n\n"
        "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid, userUid, nickname)\n"
    ),
    "src/main/kotlin/demo/vehicle/VehicleService.kt": (
        "package demo.vehicle\n\n"
        "class VehicleService(private val client: SyncEventPublisher) {\n"
        "    fun onPostInsert(vehicle: Vehicle) {\n"
        "        val json = vehicle.toJson()\n"
        '        client.publish("${json.userUid}/$ENTITY_TYPE/upsert", json.toString().toByteArray())\n'
        "    }\n"
        "\n"
        "    fun onPostUpdate(vehicle: Vehicle) {\n"
        "        val json = vehicle.toJson()\n"
        '        client.publish("${json.userUid}/$ENTITY_TYPE/upsert", json.toString().toByteArray())\n'
        "    }\n"
        "\n"
        "    fun onPostDelete(vehicle: Vehicle) {\n"
        '        client.publish("${vehicle.userUid}/$ENTITY_TYPE/delete", vehicle.uuid.toByteArray())\n'
        "    }\n"
        "\n"
        '    companion object { private const val ENTITY_TYPE = "vehicle" }\n'
        "}\n"
    ),
    "src/main/kotlin/demo/catalog/CatalogEngineSyncService.kt": (
        "package demo.catalog\n\n"
        "class CatalogEngineSyncService(private val client: MqttClient) {\n"
        "    fun onChanged(payload: ByteArray) {\n"
        "        client.publish(TOPIC, payload)\n"
        "    }\n"
        "\n"
        '    companion object { private const val TOPIC = "sync/catalog/engine" }\n'
        "}\n"
    ),
    "src/main/kotlin/demo/Clock.kt": "package demo\n\nfun nowMillis(): Long = 0L\n",
}

ANDROID = {
    "app/src/main/java/demo/sync/VehicleDatabaseModule.kt": (
        "package demo.sync\n\n"
        "object VehicleDatabaseModule {\n"
        "    fun provideVehicleEventService(controller: MqttController): EventService {\n"
        '        return MqttEventService(controller) { uid -> "$uid/vehicle/upsert" }\n'
        "    }\n"
        "\n"
        "    fun provideVehicleDeleteEventService(controller: MqttController): EventService {\n"
        '        return MqttEventService(controller) { uid -> "$uid/vehicle/delete" }\n'
        "    }\n"
        "\n"
        "    fun provideEngineEventService(controller: MqttController): EventService {\n"
        '        return MqttEventService(controller) { _ -> "sync/catalog/engine" }\n'
        "    }\n"
        "}\n"
    ),
}

WEB = {
    "src/lib/mqtt/topics.ts": (
        'export const ENTITY_TYPES = ["vehicle", "track"] as const;\n\n'
        "export function userTopics(userUid: string): string[] {\n"
        "  return ENTITY_TYPES.flatMap((et) => [`${userUid}/${et}/upsert`, `${userUid}/${et}/delete`]);\n"
        "}\n\n"
        "export function allTopics(userUid: string): string[] {\n"
        '  return [...userTopics(userUid), "sync/catalog/#"];\n'
        "}\n"
    ),
}


@unittest.skipUnless(_has("Kotlin") and _has("TypeScript"), "kotlin and typescript grammars not installed")
class TopicWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        parent = Path(cls._tmp.name).resolve()
        cls.server = _commit_repo(parent / "server", PUBLISHER)
        cls.android = _commit_repo(parent / "android", ANDROID)
        cls.web = _commit_repo(parent / "web", WEB)
        for root in (cls.server, cls.android, cls.web):
            code, _ = _run(["init", "--repo", str(root), "--provider", "static"])
            assert code == 0, root

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def tearDown(self):
        for root in (self.server, self.android, self.web):
            _git(root, "checkout", "--", ".")

    def _edit(self, root: Path, rel: str, old: str, new: str) -> None:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def _impact(self, root: Path, *peers: Path):
        args = [arg for peer in peers for arg in ("--peer", f"{peer.name}={peer}")]
        code, out = _run(["impact", "--repo", str(root), "--json", "--next", "0", *args])
        self.assertEqual(code, 0)
        return json.loads(out)

    @staticmethod
    def _sites(entry):
        return [(s["peer"], s["path"], s["name"], s["endpoint"], s["approximate"]) for s in entry["sites"]]

    def test_a_changed_publisher_names_the_subscribers_in_every_peer(self):
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleService.kt",
                   "    fun onPostDelete(vehicle: Vehicle) {\n",
                   "    fun onPostDelete(vehicle: Vehicle) {\n        check(vehicle.uuid.isNotEmpty())\n")
        impact = self._impact(self.server, self.android, self.web)
        [entry] = impact["wire"]
        self.assertEqual((entry["kind"], entry["endpoint"], entry["side"]), ("topic", "topic {}/vehicle/delete", "consumers"))
        self.assertEqual((entry["local"]["name"], entry["local"]["path"], entry["local"]["via"]),
                         ("onPostDelete", "src/main/kotlin/demo/vehicle/VehicleService.kt", ["onPostDelete"]))
        self.assertEqual(self._sites(entry), [
            ("android", "app/src/main/java/demo/sync/VehicleDatabaseModule.kt", "provideVehicleDeleteEventService",
             "topic {}/vehicle/delete", True),
            ("web", "src/lib/mqtt/topics.ts", "userTopics", "topic {}/{}/delete", True),
        ])

    def test_a_changed_payload_type_names_the_subscribers_of_the_topics_that_send_it(self):
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleJson.kt",
                   "    val nickname: String?,\n", "    val nickname: String? = null,\n")
        impact = self._impact(self.server, self.android)
        # onPostInsert and onPostUpdate build a VehicleJson through toJson(); onPostDelete sends none.
        [entry] = impact["wire"]
        self.assertEqual(entry["endpoint"], "topic {}/vehicle/upsert")
        self.assertEqual((entry["local"]["name"], entry["localMore"]), ("onPostInsert", 1))
        self.assertEqual(entry["local"]["via"], ["VehicleJson"])
        self.assertEqual([s["name"] for s in entry["sites"]], ["provideVehicleEventService"])

    def test_what_a_changed_message_does_to_its_subscribers(self):
        def scope():
            return [(r["peer"], r["verdict"], r["why"]) for r in self._impact(self.server, self.android)["wireScope"]]

        rel = "src/main/kotlin/demo/vehicle/VehicleJson.kt"
        self._edit(self.server, rel, "    val nickname: String?,\n", "    val nickname: String?,\n    val colour: String?,\n")
        self.assertEqual(scope(), [("android", "adds", ["VehicleJson gains colour"])])
        self._edit(self.server, rel, "    val nickname: String?,\n", "    val nickname: Int?,\n")
        self.assertEqual(scope(), [("android", "breaks", ["VehicleJson.nickname: String? is now Int?", "VehicleJson gains colour"])])
        _git(self.server, "checkout", "--", ".")
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleMapper.kt",
                   "VehicleJson(uuid, userUid, nickname)", "VehicleJson(uuid, userUid, nickname?.trim())")
        self.assertEqual(scope(), [("android", "check", ["toJson changed, which builds the message"])])

    def test_a_changed_payload_type_is_found_among_many_mappers_of_the_same_name(self):
        # A second toJson() in the package makes the call ambiguous by name;
        # the parameter's type says which one onPostInsert calls.
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleMapper.kt",
                   "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid, userUid, nickname)\n",
                   "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid, userUid, nickname)\n"
                   "fun Trip.toJson(): TripJson = TripJson(id)\n"
                   "class Trip(val id: String)\n"
                   "data class TripJson(val id: String)\n")
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleJson.kt",
                   "    val nickname: String?,\n", "    val nickname: String? = null,\n")
        [entry] = self._impact(self.server, self.android)["wire"]
        self.assertEqual(entry["endpoint"], "topic {}/vehicle/upsert")
        self.assertEqual((entry["local"]["name"], entry["localMore"], entry["local"]["via"]),
                         ("onPostInsert", 1, ["VehicleJson"]))
        self.assertEqual([s["name"] for s in entry["sites"]], ["provideVehicleEventService"])

    def test_an_exact_topic_meets_a_literal_and_a_wildcard_subscription(self):
        self._edit(self.server, "src/main/kotlin/demo/catalog/CatalogEngineSyncService.kt",
                   "        client.publish(TOPIC, payload)\n", "        client.publish(TOPIC, payload.copyOf())\n")
        [entry] = self._impact(self.server, self.android, self.web)["wire"]
        self.assertEqual(entry["endpoint"], "topic sync/catalog/engine")
        self.assertEqual(self._sites(entry), [
            ("android", "app/src/main/java/demo/sync/VehicleDatabaseModule.kt", "provideEngineEventService",
             "topic sync/catalog/engine", False),
            ("web", "src/lib/mqtt/topics.ts", "allTopics", "topic sync/catalog/#", False),
        ])

    def test_a_changed_subscriber_names_the_publishers(self):
        self._edit(self.android, "app/src/main/java/demo/sync/VehicleDatabaseModule.kt",
                   '{ uid -> "$uid/vehicle/upsert" }', '{ userUid -> "$userUid/vehicle/upsert" }')
        [entry] = self._impact(self.android, self.server)["wire"]
        self.assertEqual((entry["kind"], entry["endpoint"], entry["side"]), ("topic", "topic {}/vehicle/upsert", "producers"))
        self.assertEqual([(s["peer"], s["name"]) for s in entry["sites"]],
                         [("server", "onPostInsert"), ("server", "onPostUpdate")])

    def test_a_change_no_topic_is_built_from_names_no_subscriber(self):
        self._edit(self.server, "src/main/kotlin/demo/Clock.kt", "= 0L", "= 1L")
        self.assertEqual(self._impact(self.server, self.android, self.web)["wire"], [])

    def test_the_impact_text_names_subscribers_and_the_other_places_here(self):
        self._edit(self.server, "src/main/kotlin/demo/vehicle/VehicleJson.kt",
                   "    val nickname: String?,\n", "    val nickname: String? = null,\n")
        code, out = _run(["impact", "--repo", str(self.server), "--next", "0", "--peer", f"android={self.android}"])
        self.assertEqual(code, 0)
        self.assertIn("Subscribers of topic {}/vehicle/upsert, onPostInsert src/main/kotlin/demo/vehicle/VehicleService.kt:6"
                      " and 1 more here (via VehicleJson):", out)
        self.assertIn("  - android:app/src/main/java/demo/sync/VehicleDatabaseModule.kt:5 provideVehicleEventService"
                      " topic {}/vehicle/upsert ~", out)

    def test_a_route_brief_names_the_publishers_of_a_topic_a_task_lands_on(self):
        code, out = _run(["route", "--repo", str(self.android), "--task", "Change provideVehicleEventService",
                          "--format", "brief", "--peer", f"server={self.server}"])
        self.assertEqual(code, 0)
        self.assertIn("- Publishers of topic {}/vehicle/upsert (provideVehicleEventService, "
                      "app/src/main/java/demo/sync/VehicleDatabaseModule.kt:5, via provideVehicleEventService):", out)
        self.assertIn("  - server:src/main/kotlin/demo/vehicle/VehicleService.kt:6 onPostInsert topic {}/vehicle/upsert"
                      " (approximate)", out)

    def test_a_publisher_whose_helper_calls_a_changed_function_has_no_other_side(self):
        # The second hop from a publisher reaches only types: a function its helper
        # calls is not what its message is built from.
        stamp = self.server / "src/main/kotlin/demo/catalog/Stamp.kt"
        _write_files(self.server, {"src/main/kotlin/demo/catalog/Stamp.kt": (
            "package demo.catalog\n\nimport demo.nowMillis\n\nfun stamp(): Long = nowMillis()\n")})
        self._edit(self.server, "src/main/kotlin/demo/catalog/CatalogEngineSyncService.kt",
                   "        client.publish(TOPIC, payload)\n", "        stamp()\n        client.publish(TOPIC, payload)\n")
        _git(self.server, "add", "-A")
        _git(self.server, "commit", "-qm", "stamp")
        self.addCleanup(lambda: stamp.unlink(missing_ok=True))
        self.addCleanup(_git, self.server, "reset", "--hard", "HEAD~1")
        self._edit(self.server, "src/main/kotlin/demo/Clock.kt", "= 0L", "= 1L")
        self.assertEqual(self._impact(self.server, self.android)["wire"], [])
        # Changing the helper itself does reach the topic.
        self._edit(self.server, "src/main/kotlin/demo/catalog/Stamp.kt", "= nowMillis()", "= nowMillis() + 1")
        [entry] = self._impact(self.server, self.android)["wire"]
        self.assertEqual((entry["endpoint"], entry["local"]["via"]), ("topic sync/catalog/engine", ["stamp"]))

    def test_graph_query_unmatched_says_when_nothing_was_checked(self):
        code, out = _run(["graph", "query", "unmatched", "--repo", str(self.server),
                          "--peer", f"ios={self.server.parent / 'nowhere'}"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("No peer's map could be read, so no topic was checked."), out)
        code, out = _run(["graph", "query", "unmatched", "nothing-like-this", "--repo", str(self.server),
                          "--peer", f"android={self.android}"])
        self.assertEqual((code, out.strip()), (0, "No topic here to check."))

    def test_graph_query_unmatched_lists_the_topics_with_no_other_side(self):
        code, out = _run(["graph", "query", "unmatched", "--repo", str(self.web),
                          "--peer", f"server={self.server}", "--json"])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["peers"], ["server"])
        # {}/{}/upsert and {}/{}/delete meet the vehicle topics; sync/catalog/# meets the engine topic.
        self.assertEqual(result["unmatched"], [])
        code, out = _run(["graph", "query", "unmatched", "--repo", str(self.server), "--peer", f"android={self.android}"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "Every topic here meets another side among the peers (android).")
        _write_files(self.android, {"app/src/main/java/demo/sync/TrackModule.kt": (
            "package demo.sync\n\n"
            "object TrackModule {\n"
            "    fun provideTrackEventService(controller: MqttController): EventService {\n"
            '        return MqttEventService(controller) { uid -> "$uid/track/upsert" }\n'
            "    }\n"
            "    fun provideTrackDeleteEventService(controller: MqttController): EventService {\n"
            '        return MqttEventService(controller) { uid -> "$uid/track/upsert" }\n'
            "    }\n"
            "}\n")})
        self.addCleanup((self.android / "app/src/main/java/demo/sync/TrackModule.kt").unlink)
        code, out = _run(["graph", "query", "unmatched", "track", "--repo", str(self.android), "--peer", f"server={self.server}"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines(), [
            "Subscribed to here, no peer publishes (server):",
            "  - {}/track/upsert: provideTrackEventService app/src/main/java/demo/sync/TrackModule.kt:5 and 1 more here",
        ])

    def test_graph_query_names_only_the_topic_asked_for(self):
        rel = "src/main/kotlin/demo/catalog/CatalogEngineSyncService.kt"
        self._edit(self.server, rel, "        client.publish(TOPIC, payload)\n",
                   '        client.publish(TOPIC, payload); client.publish("${payload.size}/vehicle/delete", payload)\n')
        code, out = _run(["graph", "query", "consumers", "topic:sync/catalog/engine", "--repo", str(self.server),
                          "--peer", f"android={self.android}", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual([e["endpoint"] for e in json.loads(out)["wire"]], ["topic sync/catalog/engine"])

    def test_graph_query_names_the_subscribers_of_a_topic(self):
        code, out = _run(["graph", "query", "consumers", "topic:{uid}/vehicle/upsert", "--repo", str(self.server),
                          "--peer", f"android={self.android}", "--peer", f"web={self.web}", "--json"])
        self.assertEqual(code, 0)
        [entry] = json.loads(out)["wire"]
        self.assertEqual((entry["endpoint"], entry["localMore"]), ("topic {}/vehicle/upsert", 1))
        self.assertEqual([(s["peer"], s["name"]) for s in entry["sites"]],
                         [("android", "provideVehicleEventService"), ("web", "userTopics")])


if __name__ == "__main__":
    unittest.main()
