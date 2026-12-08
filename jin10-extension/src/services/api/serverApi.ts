/** 团队服务端接口（与 jin10-server/app/api 对应） */
import type { ParseReport } from '@/types/messages';
import type { ImageAsset, NewsMaterial } from '@/types/material';
import type { AuthSession, SessionTeam, SessionUser } from '@/types/settings';
import { apiRequest } from './apiClient';

/** 服务端素材 = 本地素材字段 + 服务端维护字段 */
export type ServerMaterial = Omit<NewsMaterial, 'fingerprint' | 'sync_status' | 'collector_id'> & {
  fingerprint: string;
  created_by: string | null;
};

export interface SyncResult {
  client_id: string;
  outcome: 'created' | 'merged' | 'unchanged' | 'deleted';
  material: ServerMaterial | null;
}

interface LoginResponse {
  access_token: string;
  expires_at: string;
  user: SessionUser;
  team: SessionTeam;
}

export async function login(apiBaseUrl: string, email: string, password: string): Promise<AuthSession> {
  const res = await apiRequest<LoginResponse>('/api/auth/login', {
    method: 'POST',
    baseUrl: apiBaseUrl,
    json: { email, password },
  });
  return { api_base_url: apiBaseUrl, ...res };
}

/** 本地素材 → 推送载荷（只含采集端负责的字段；AI / 编辑字段由服务端维护） */
export function toMaterialIn(m: NewsMaterial) {
  return {
    id: m.id,
    source: m.source,
    source_item_id: m.source_item_id,
    fingerprint: m.fingerprint,
    item_kind: m.item_kind,
    locked: m.locked,
    tags: m.tags,
    detail_url: m.detail_url,
    title: m.title,
    flash_title: m.flash_title,
    content: m.content,
    content_raw: m.content_raw,
    plus_title: m.plus_title,
    has_plus_link: m.has_plus_link,
    images: m.images,
    publish_time: m.publish_time,
    url: m.url,
    raw_html: m.raw_html,
    collect_time: m.collect_time,
    collect_method: m.collect_method,
    interpretation_status: m.interpretation_status,
    interpretation: m.interpretation,
    analyze_requested: m.analyze_requested,
    deleted_at: m.deleted_at,
  };
}

/** 服务端素材 → 本地记录（标记为已同步） */
export function fromServer(s: ServerMaterial): NewsMaterial {
  const { created_by, ...rest } = s;
  return { ...rest, collector_id: created_by, sync_status: 'synced', schema_version: 1 };
}

export async function pushMaterials(materials: NewsMaterial[], session?: AuthSession): Promise<SyncResult[]> {
  const res = await apiRequest<{ results: SyncResult[] }>('/api/materials/sync', {
    method: 'POST',
    session,
    json: { materials: materials.map(toMaterialIn) },
  });
  return res.results;
}

/** Serialized payload size used to stay below serverless request/response limits. */
export function pushPayloadBytes(materials: NewsMaterial[]): number {
  return new TextEncoder().encode(JSON.stringify({ materials: materials.map(toMaterialIn) })).byteLength;
}

export function fetchChanges(cursor: string | null, limit = 200, session?: AuthSession) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) params.set('cursor', cursor);
  return apiRequest<{ items: ServerMaterial[]; next_cursor: string | null; has_more: boolean }>(
    `/api/materials/changes?${params}`, { session },
  );
}

export async function missingAssets(ids: string[], session?: AuthSession): Promise<string[]> {
  if (ids.length === 0) return [];
  const res = await apiRequest<{ missing: string[] }>('/api/assets/exists', { method: 'POST', json: { ids }, session });
  return res.missing;
}

export async function uploadAsset(asset: ImageAsset, session?: AuthSession): Promise<void> {
  const blob = await (await fetch(asset.data_url)).blob();
  const upload = await apiRequest<{ exists: boolean; upload_id?: string; chunk_size?: number }>(`/api/assets/uploads/${asset.id}`, {
    method: 'POST',
    session,
    headers: {
      'Content-Type': asset.mime,
      'X-Source-Url': encodeURIComponent(asset.source_url),
      'X-Asset-Size': String(blob.size),
    },
  });
  if (upload.exists) return;
  if (!upload.upload_id || !upload.chunk_size) throw new Error('服务端没有返回有效的图片上传任务');
  const chunkCount = Math.ceil(blob.size / upload.chunk_size);
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()));
  const sha256 = [...digest].map((value) => value.toString(16).padStart(2, '0')).join('');
  for (let index = 0; index < chunkCount; index++) {
    await apiRequest<void>(`/api/assets/uploads/${upload.upload_id}/${index}`, {
      method: 'PUT', session,
      body: blob.slice(index * upload.chunk_size, (index + 1) * upload.chunk_size),
      headers: { 'Content-Type': 'application/octet-stream' },
    });
  }
  await apiRequest<void>(`/api/assets/uploads/${upload.upload_id}/complete`, {
    method: 'POST', session,
    json: { source_url: asset.source_url, mime: asset.mime, size: blob.size, sha256, chunk_count: chunkCount },
  });
}

/** 部署脚本在网页目录写出的最新插件版本 */
export async function latestExtensionVersion(): Promise<string | null> {
  const res = await apiRequest<{ version?: string }>('/extension-version.json');
  return res.version ?? null;
}

export async function reportParse(report: ParseReport, version: string): Promise<void> {
  await apiRequest('/api/parse-reports', { method: 'POST', json: { ...report, extension_version: version } });
}
