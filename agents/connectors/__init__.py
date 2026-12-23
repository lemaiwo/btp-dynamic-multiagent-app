"""The connector library (design 2026-12-23, 2.66.0).

An admin keeps a catalogue of connectors (``connectors``: type, name,
description, configuration, audience); a web chat user enables some of them,
signs in where a connector is personal, and the orchestrator and that user's
personal agents use them in that user's own conversations. Anything that
leaves (a mail, a meeting, a write of a generic MCP tool) waits for the user's
confirmation card.

Modules: ``config`` (the one reading of each type's configuration), ``types``
(the type registry), ``store`` (the catalogue, users' enablement, the
``share_tools`` mirror and the reach rule of an agent save). This package
imports nothing at module level beyond the standard library and the
database layer, so ``agents.db`` and the admin gate can use it without
loading a toolset.
"""
