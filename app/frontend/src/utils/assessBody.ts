// The POST /api/assess/runs request body (#193). Kept as a tiny pure helper so the
// exact wire shape is locked by a test: the UI picker rework must not change what a
// given selection sends.
//
// Contract (do not change without the backend): the body is
//   { workspace_filter: { mode, workspace_ids }, catalogs: [], schemas: [] }
// The server (app/server/scope.py `normalize_scope` + `scope_hash`) canonicalizes this
// into an order-/case-independent scope and hashes it (16-char sha256) to line up the
// "Readiness over time" trend and Compare. Two *equivalent* selections must therefore
// produce a byte-identical body here, so the server derives the identical scope + hash.
// `catalogs: []` means "assess all accessible catalogs" (not "none"); `schemas` is only
// meaningful when exactly one catalog is selected.
import type { WorkspaceFilterValue } from '../types';

export interface AssessRunBody {
  workspace_filter: { mode: WorkspaceFilterValue['mode']; workspace_ids: string[] };
  catalogs: string[];
  schemas: string[];
}

export function buildAssessBody(
  workspaceFilter: WorkspaceFilterValue,
  catalogs: string[],
  schemas: string[],
): AssessRunBody {
  return {
    workspace_filter: { mode: workspaceFilter.mode, workspace_ids: workspaceFilter.workspace_ids },
    catalogs,
    schemas,
  };
}
