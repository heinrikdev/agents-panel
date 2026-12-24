import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:agents_deck_ui/agents_deck_ui.dart';
import 'package:flutter/foundation.dart';

import 'extras.dart';

/// Reads the local daemon through the bundled Windows helper. The helper uses
/// Go's AF_UNIX support and returns both the agent state and PC metrics on stdout.
class WindowsAgentsSource implements AgentsSource {
  WindowsAgentsSource(this.extras) {
    unawaited(refresh());
    _timer = Timer.periodic(const Duration(seconds: 4), (_) => refresh());
  }

  final ValueNotifier<Extras?> extras;
  final _snapshot = ValueNotifier(
    const AgentsSnapshot(link: AgentsLink.connecting),
  );
  final _cpu = <double>[];
  late final Timer _timer;
  bool _busy = false;
  bool _closed = false;

  @override
  ValueListenable<AgentsSnapshot> get snapshot => _snapshot;

  @override
  Future<void> refresh() async {
    if (_busy || _closed) return;
    _busy = true;
    try {
      final folder = File(Platform.resolvedExecutable).parent.path;
      final executable = '$folder${Platform.pathSeparator}deck-extras.exe';
      if (!File(executable).existsSync()) {
        throw StateError('deck-extras.exe is missing. Extract the entire ZIP.');
      }
      final result = await Process.run(
        executable,
        const [],
        stdoutEncoding: utf8,
      ).timeout(const Duration(seconds: 6));
      if (_closed) return;
      if (result.exitCode != 0) {
        throw StateError('The Windows helper could not read the local deck.');
      }
      final response =
          jsonDecode(result.stdout as String) as Map<String, dynamic>;
      final metrics = response['extras'] as Map<String, dynamic>;
      final system = metrics['mac'] as Map<String, dynamic>;
      if (system['cpu'] case final num cpu) {
        _cpu.add(cpu.toDouble());
        if (_cpu.length > 60) _cpu.removeAt(0);
      }
      system['cpuHistory'] = _cpu;
      extras.value = Extras.fromJson(metrics);
      if (response['state'] case final Map<String, dynamic> state) {
        _snapshot.value = AgentsSnapshot(
          link: AgentsLink.connected,
          state: AgentsState.fromJson(state),
        );
      } else {
        _offline(response['problem'] as String? ?? 'agentctl is unavailable.');
      }
    } catch (error) {
      if (!_closed) {
        _offline(
          error is StateError
              ? error.message
              : 'The Windows helper is unavailable.',
        );
      }
    } finally {
      _busy = false;
    }
  }

  void _offline(String problem) {
    _snapshot.value = _snapshot.value.copyWith(
      link: AgentsLink.offline,
      problem: problem,
    );
  }

  static const _unavailable = AgentsResult(
    AgentsResultKind.failed,
    'This action is unavailable in the Windows panel.',
  );

  @override
  Future<AgentsResult> answer(
    String agentId,
    String promptId,
    String key,
  ) async => _unavailable;
  @override
  Future<AgentsResult> focus(String agentId) async => _unavailable;
  @override
  Future<AgentsResult> interrupt(String agentId) async => _unavailable;
  @override
  Future<AgentsResult> dismiss(String agentId) async => _unavailable;
  @override
  Future<AgentsResult> resume(String agentId) async => _unavailable;
  @override
  Future<AgentsResult> hatch(String agentId) async => _unavailable;
  @override
  Future<AgentsResult> move(String agentId, int slot) async => _unavailable;
  @override
  Future<List<LiveSession>> liveSessions() async => const [];
  @override
  Future<AgentsResult> addLive(String sessionId, {int? slot}) async =>
      _unavailable;
  @override
  Future<AgentsResult> setHat(
    String agentId, {
    String? shape,
    String? color,
    bool auto = false,
  }) async => _unavailable;
  @override
  Future<List<AgentAccount>> accounts() async => const [];
  @override
  Future<AgentsResult> handoff(String agentId, String account) async =>
      _unavailable;
  @override
  Future<AgentsResult> magicView(List<String> ids) async => _unavailable;

  @override
  void dispose() {
    _closed = true;
    _timer.cancel();
    _snapshot.dispose();
  }
}
