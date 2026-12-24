import 'dart:async';
import 'dart:io';
import 'dart:math' as math;

import 'package:agents_deck_ui/agents_deck_ui.dart';
import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';

import 'battery.dart';
import 'chat.dart';
import 'rename.dart';
import 'extras.dart';
import 'new_agent.dart';
import 'sessions.dart';
import 'tunnel.dart';
import 'windows_agents.dart';

/// The app's private files: on Android MainActivity writes them from intent
/// extras; on the iPhone they're copied into Documents with
/// `xcrun devicectl device copy to` (tool/iphone.sh).
/// (iOS gives the app no HOME: its temp folder is the container's tmp.)
final filesDir = Platform.isIOS
    ? '${Directory.systemTemp.parent.path}/Documents'
    : '/data/user/0/dev.raiget.agentsdeck/files';

/// The pairing bundle (`agentctl pair tablet --bundle FILE`), from the
/// `bundle` extra.
final bundlePath = '$filesDir/agents.json';

/// The Mac's address on the Wi-Fi, from the `host` extra: the Mac's
/// usb-link.sh sends it whenever the cable is plugged in.
final hostPath = '$filesDir/host.txt';

/// The Mac's Cloudflare Tunnel hostnames, "deck,extras" (the `tunnel`
/// extra): the way in when neither the cable nor the Wi-Fi reach it.
final tunnelPath = '$filesDir/tunnel.txt';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  // Kiosk: no status bar, no navigation bar (an edge swipe shows them for a
  // moment).
  if (!Platform.isWindows) {
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
  }
  // Landscape either way up, by the sensor: the manifest's sensorLandscape
  // (Flutter's landscapeLeft/Right would obey the rotation lock instead).
  // On the Mac itself (the panel app): agentctl's and deck-extras' unix
  // sockets. On the tablet: the deck over USB or Wi-Fi with its certificate.
  final (AgentsConfig?, String?) Function() load;
  int Function()? extrasPort;
  if (Platform.isWindows) {
    load = () => (null, null);
  } else if (Platform.isMacOS) {
    load = localAgentsConfig;
  } else {
    final route = DeckRoute()..start();
    load = route.load;
    extrasPort = () => route.extrasPort;
  }
  late final ExtrasClient extras;
  final AgentsSource source;
  if (Platform.isWindows) {
    late final WindowsAgentsSource windows;
    extras = ExtrasClient(
      load,
      localRequest: WindowsAgentsSource.request,
      onLocalChange: () => windows.refresh(),
    );
    source = windows = WindowsAgentsSource(extras.extras);
  } else {
    extras = ExtrasClient(load, port: extrasPort)..start();
    source = TabletAgentsClient(loadConfig: load, extras: extras);
    DeckCompactor(source).start();
  }
  if (Platform.isAndroid) DoneAlert(source).start();
  final battery = DeviceBattery()..start();
  runApp(TabletDeck(source: source, extras: extras, battery: battery));
}

/// The deck's client, but Stop and Focus go through deck-extras on the Mac:
/// the tablet's cert only has the act scope (dismiss wants admin), and Focus
/// there opens a terminal for an agent none shows.
class TabletAgentsClient extends HttpAgentsClient {
  TabletAgentsClient({super.loadConfig, required this.extras});

  final ExtrasClient extras;

  @override
  Future<AgentsResult> focus(String agentId) async {
    final (id, err) = await extras.focus(agentId);
    return id != null
        ? AgentsResult.ok
        : AgentsResult(AgentsResultKind.failed, err ?? 'failed');
  }

  @override
  Future<AgentsResult> dismiss(String agentId) async {
    final (id, err) = await extras.stop(agentId);
    return id != null
        ? AgentsResult.ok
        : AgentsResult(AgentsResultKind.failed, err ?? 'failed');
  }
}

/// A sound and a short buzz on the tablet when an agent finishes its turn
/// (working → idle) or stops to ask you something (working → waiting). The
/// sound is Android's notification sound, at the notification volume: turn
/// that down to silence it.
class DoneAlert {
  DoneAlert(this.source);

  static const _channel = MethodChannel('agentsdeck/alert');

  final AgentsSource source;
  Map<String, AgentStatus>? _was;
  DateTime _last = DateTime(0);

  void start() => source.snapshot.addListener(_check);

  void _check() {
    final agents = source.snapshot.value.state?.agents;
    if (agents == null) return;
    final now = {for (final a in agents) a.id: a.status};
    final was = _was;
    _was = now;
    if (was == null) return; // the first look: nothing just finished
    final done = now.entries.any(
      (e) =>
          was[e.key] == AgentStatus.running &&
          (e.value == AgentStatus.idle || e.value == AgentStatus.waiting),
    );
    // Several at once (or a flicker): one alert.
    if (done && DateTime.now().difference(_last).inSeconds >= 3) {
      _last = DateTime.now();
      _channel.invokeMethod<void>('done').ignore();
    }
  }
}

/// No holes, per page: when an agent leaves (or one is dragged to another
/// page), each page closes its gaps, the agents after a gap shifting over;
/// and a page left empty between others is taken out, the pages after it
/// moving up. Agents stay on the page they were put on.
class DeckCompactor {
  DeckCompactor(this.source);

  static const _cells = 16;

  final AgentsSource source;
  Set<String> _seen = const {};
  Map<String, int> _pages = const {};
  bool _first = true;
  bool _busy = false;

  void start() => source.snapshot.addListener(_check);

  void _check() {
    final agents = source.snapshot.value.state?.agents;
    if (agents == null) return;
    final ids = {for (final a in agents) a.id};
    final pages = {for (final a in agents) a.id: a.slot ~/ _cells};
    // On the first state too: holes left while the app was closed.
    final left = _first || _seen.difference(ids).isNotEmpty;
    final moved = pages.entries.any(
      (e) => _pages[e.key] != null && _pages[e.key] != e.value,
    );
    _first = false;
    _seen = ids;
    _pages = pages;
    if (left || moved) unawaited(_compact());
  }

  Future<void> _compact() async {
    if (_busy) return;
    _busy = true;
    try {
      // Give the deck a moment: agents can leave several at once.
      await Future<void>.delayed(const Duration(milliseconds: 600));
      final agents = [...?source.snapshot.value.state?.agents]
        ..sort((a, b) => a.slot.compareTo(b.slot));
      // The pages that have agents, in order, become pages 0, 1, 2...
      final rank = <int, int>{};
      for (final a in agents) {
        rank.putIfAbsent(a.slot ~/ _cells, () => rank.length);
      }
      final used = <int, int>{};
      for (final a in agents) {
        final page = rank[a.slot ~/ _cells]!;
        final i = used[page] = (used[page] ?? -1) + 1;
        // Targets grow with the slot and never pass it, so every agent
        // before this one has already left this target.
        final target = page * _cells + i;
        if (a.slot != target) await source.move(a.id, target);
      }
    } finally {
      _busy = false;
    }
  }
}

/// Which way to reach the deck: through the USB cable when the Mac forwards
/// it (`adb reverse tcp:7341 tcp:7341` makes it 127.0.0.1 here, no network
/// needed), else the Mac's Wi-Fi address the cable last told us, else the
/// Mac's Cloudflare Tunnel (see TunnelBridge), else the bundle's own URL.
/// The listener's certificate is pinned by fingerprint, so any of these
/// reaches only this Mac's deck.
class DeckRoute {
  bool _usb = false;

  /// The Wi-Fi address answered on the last probe (null: not probed yet).
  bool? _lan;
  int _port = 7341;
  TunnelBridge? _tunnel;

  void start() {
    unawaited(_probe());
    Timer.periodic(const Duration(seconds: 3), (_) => _probe());
  }

  static Future<bool> _reaches(Object host, int port, int ms) async {
    try {
      final s = await Socket.connect(
        host,
        port,
        timeout: Duration(milliseconds: ms),
      );
      s.destroy();
      return true;
    } catch (_) {
      return false;
    }
  }

  String? _host() {
    try {
      final h = File(hostPath).readAsStringSync().trim();
      if (h.isNotEmpty) return h;
    } catch (_) {}
    return null;
  }

  Future<void> _probe() async {
    _usb = await _reaches(InternetAddress.loopbackIPv4, _port, 600);
    if (_usb) return;
    final h = _host();
    _lan = h != null && await _reaches(h, _port, 1200);
    if (_lan!) return;
    _tunnel ??= TunnelBridge.fromFile(tunnelPath);
    await _tunnel?.start();
  }

  bool get _viaTunnel => !_usb && _lan == false && (_tunnel?.ready ?? false);

  /// deck-extras' port for the route [load] gave.
  int get extrasPort => _viaTunnel ? _tunnel!.extrasPort! : ExtrasClient.port;

  (AgentsConfig?, String?) load() {
    final (cfg, why) = AgentsConfig.load(paths: [bundlePath]);
    if (cfg == null) return (null, why);
    if (cfg.url.hasPort && !_viaTunnel) _port = cfg.url.port;
    final Uri url;
    if (_usb) {
      url = cfg.url.replace(host: '127.0.0.1');
    } else if (_viaTunnel) {
      url = cfg.url.replace(host: '127.0.0.1', port: _tunnel!.deckPort);
    } else if (_host() case final h?) {
      url = cfg.url.replace(host: h);
    } else {
      return (cfg, null);
    }
    return (
      AgentsConfig(
        url: url,
        name: cfg.name,
        ca: cfg.ca,
        cert: cfg.cert,
        key: cfg.key,
        fingerprint: cfg.fingerprint,
      ),
      null,
    );
  }
}

/// The deck exactly as the desk panel draws it (laid out at the panel's
/// 720×720) in the middle, Claude's usage on the left and the Mac's load on
/// the right: 1200×720 design pixels, scaled to the screen.
class TabletDeck extends StatefulWidget {
  const TabletDeck({
    super.key,
    required this.source,
    required this.extras,
    required this.battery,
  });

  final AgentsSource source;
  final ExtrasClient extras;
  final DeviceBattery battery;

  static const design = 720.0;
  static const side = 240.0;
  static const width = design + 2 * side;

  @override
  State<TabletDeck> createState() => _TabletDeckState();
}

class _TabletDeckState extends State<TabletDeck> {
  static const design = TabletDeck.design;
  static const side = TabletDeck.side;
  static const width = TabletDeck.width;

  AgentsSource get source => widget.source;
  ExtrasClient get extras => widget.extras;

  /// The deck's own Overlay: "+ new agent" lays the picker over the deck.
  final _deckOverlay = GlobalKey<OverlayState>();
  OverlayEntry? _picker;

  void _openPicker() => _openOver(
    (close) => NewAgentPicker(
      client: extras,
      source: source,
      slot: null,
      onClose: close,
    ),
  );

  void _openChat(Agent a) => _openOver(
    (close) => ChatScreen(
      client: extras,
      source: source,
      agentId: a.id,
      onClose: close,
    ),
  );

  void _openRename(Agent a) => _openOver(
    (close) => RenameScreen(client: extras, agent: a, onClose: close),
  );

  void _openSessions([String? folder]) => _openOver(
    (close) => SessionsPicker(client: extras, onClose: close, folder: folder),
  );

  /// Lays one of the tablet's screens over the deck; a second tap on a panel
  /// button while one is open does nothing.
  void _openOver(Widget Function(VoidCallback close) screen) {
    if (_picker != null) return;
    late final OverlayEntry entry;
    void close() {
      if (_picker != entry) return;
      entry.remove();
      _picker = null;
    }

    entry = OverlayEntry(
      builder: (context) => TweenAnimationBuilder<double>(
        tween: Tween(begin: 0, end: 1),
        duration: const Duration(milliseconds: 180),
        curve: Curves.easeOutCubic,
        builder: (context, t, child) => Opacity(
          opacity: t,
          child: Transform.scale(scale: 0.96 + 0.04 * t, child: child),
        ),
        child: ColoredBox(color: DeckHud.bg, child: screen(close)),
      ),
    );
    _picker = entry;
    _deckOverlay.currentState?.insert(entry);
  }

  @override
  Widget build(BuildContext context) {
    return WidgetsApp(
      color: DeckHud.accent,
      debugShowCheckedModeBanner: false,
      builder: (context, _) => ColoredBox(
        color: DeckHud.bg,
        child: LayoutBuilder(
          builder: (context, box) => DeckPixels(
            devicePerDesign:
                math.min(box.maxWidth / width, box.maxHeight / design) *
                MediaQuery.devicePixelRatioOf(context),
            // Tight: FittedBox scales the 1200×720 design up or down to the
            // screen (under Center it stayed at 1200×720 on a bigger one).
            child: SizedBox.expand(
              child: FittedBox(
                child: SizedBox(
                  width: width,
                  height: design,
                  child: Row(
                    children: [
                      SizedBox(
                        width: side,
                        child: AiPanel(
                          extras: extras.extras,
                          battery: widget.battery.battery,
                          onUse: extras.useAccount,
                          onLogin: Platform.isWindows
                              ? null
                              : extras.loginAccount,
                        ),
                      ),
                      SizedBox.square(
                        dimension: design,
                        // An Overlay for drag-to-rearrange (no Navigator).
                        child: Overlay(
                          key: _deckOverlay,
                          initialEntries: [
                            OverlayEntry(
                              builder: (context) => AgentsApp(
                                source: source,
                                // Android takes edge swipes for its own Back.
                                backButton: true,
                                pairingCard: (problem) =>
                                    PairingCard(problem: problem),
                                // An inventory: only real pages, and
                                // always an empty one at the end.
                                needsYouPage: false,
                                sparePage: true,
                                dimClosed: true,
                                // A free cell or the empty deck: start
                                // Claude in a folder of ~/projetos.
                                // "chat" on an agent's page: its whole
                                // conversation, and send it messages.
                                onChat: _openChat,
                                // Tap the name on an agent's page.
                                onRename: Platform.isWindows
                                    ? null
                                    : _openRename,
                                tileNumberStyle:
                                    Platform.isMacOS || Platform.isWindows
                                    ? DeckHud.rm(26, DeckHud.dim, weight: 800)
                                    : null,
                                // A free cell: tap for a new agent (a
                                // folder starts it), hold to continue a
                                // session.
                                newAgent: (slot, close) => NewAgentPicker(
                                  client: extras,
                                  source: source,
                                  slot: slot,
                                  onClose: close,
                                ),
                                continueSession: (slot, close) =>
                                    SessionsPicker(
                                      client: extras,
                                      onClose: close,
                                    ),
                              ),
                            ),
                          ],
                        ),
                      ),
                      SizedBox(
                        width: side,
                        child: MacPanel(
                          extras: extras.extras,
                          onNewAgent: _openPicker,
                          onContinue: _openSessions,
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

/// Shown until a bundle arrives (or when the saved one is unusable).
class PairingCard extends StatelessWidget {
  const PairingCard({super.key, this.problem});

  final String? problem;

  @override
  Widget build(BuildContext context) {
    final body = DeckHud.mono(
      size: 17,
      color: DeckHud.ink,
    ).copyWith(height: 1.5);
    return Padding(
      padding: const EdgeInsets.all(48),
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            'agents deck',
            style: DeckHud.rm(28, DeckHud.accent, weight: 700),
          ),
          const SizedBox(height: 24),
          if (Platform.isWindows)
            Text(problem ?? 'Waiting for local agentctl…', style: body)
          else ...[
            Text('not paired yet. on the mac, run:', style: body),
            const SizedBox(height: 12),
            Text(
              'agentctl pair tablet --bundle FILE',
              style: DeckHud.rm(17, DeckHud.accent),
            ),
            const SizedBox(height: 12),
            Text(
              'then send it with\n'
              'adb shell am start -n dev.raiget.agentsdeck/.MainActivity '
              '--es bundle "\$(base64 -i FILE)"',
              style: body,
            ),
            if (problem case final p?) ...[
              const SizedBox(height: 24),
              Text(p, style: DeckHud.mono(size: 15, color: DeckHud.accent)),
            ],
          ],
        ],
      ),
    );
  }
}
