import { locale, msg, translate, translateApi } from "./i18n";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:5080";
export const WS_URL = API_URL.replace(/^http/, "ws");

export type TargetKind = "Person" | "Company" | "Institution" | "GovernmentArea" | "Country";

export interface Target {
  id: string;
  name: string;
  kind: TargetKind;
  aliases: string[];
  keywords: string[];
  excludedTerms: string[];
  handles: Record<string, string>;
  enabled: boolean;
  /** AAAA-MM-DD o AAAA; afina la revisión en listas negras. */
  birthDate?: string | null;
  nationality?: string | null;
  /** "rfc", "curp", "pasaporte" → valor. */
  identifiers?: Record<string, string>;
  createdAt?: string;
  updatedAt?: string | null;
  /** Baja lógica: enabled=false, con fecha, quién y por qué. */
  deactivatedAt?: string | null;
  deactivatedByEmail?: string | null;
  deactivationReason?: string | null;
}

/** Lo que trae la búsqueda del selector de objetivos. */
export type TargetSummary = Pick<Target, "id" | "name" | "kind" | "enabled" | "aliases">;

export interface TargetSearch {
  items: TargetSummary[];
  /** Cuántos hay con la búsqueda y el tipo elegido. */
  total: number;
  /** Cuántos hay de cada tipo con la búsqueda (sin el filtro de tipo). */
  kinds: Partial<Record<TargetKind, number>>;
}

export interface TargetSearchParams {
  q?: string;
  kind?: TargetKind | "";
  status?: "active" | "inactive" | "all";
  limit?: number;
  offset?: number;
}

export type TargetInput = Omit<Target, "id" | "enabled" | "createdAt" | "updatedAt" | "deactivatedAt" | "deactivatedByEmail" | "deactivationReason">;

export interface Risk {
  targetId: string;
  at: string;
  index: number;
  level: "Low" | "Medium" | "High";
  label: string;
  color: string;
  mediaScore: number;
  surveyScore: number | null;
  negativity: number;
  severity: number;
  volumeAnomaly: number;
  mentions: number;
  positive: number;
  negative: number;
  neutral: number;
  topDrivers: string[];
  /** Puntos que sumaron las coincidencias confirmadas en listas negras. */
  watchlistImpact: number;
}

export interface Mention {
  id: string;
  source: string;
  url: string;
  author: string;
  authorName: string | null;
  followers: number;
  publishedAt: string;
  text: string;
  sentiment: Sentiment;
  score: number;
  severe: boolean;
  topic: string | null;
  summary: string | null;
  interactions: number;
  /** Lo cambió un analista; originalSentiment es lo que dijo el análisis automático. */
  corrected: boolean;
  originalSentiment: Sentiment | null;
  correctedBy: string | null;
  /** Lugar asignado para el mapa ("Monterrey, Nuevo León") y de qué pista salió. */
  place?: string | null;
  placeMethod?: GeoMethod | null;
}

export type Sentiment = "positive" | "negative" | "neutral";

export interface Breakdown {
  bySourceAndSentiment: { source: string; sentiment: string; count: number }[];
  influencers: { author: string; followers: number; mentions: number; negative: number }[];
  topics: { topic: string; count: number }[];
}

export interface Alert {
  id?: number | null;
  kind: string;
  title: string;
  message: string;
  mentionId?: string | null;
  at?: string | null;
}

export interface SurveyOption {
  value: string;
  label: string;
  weight: number | null;
}

export interface SurveyQuestion {
  id: string;
  number: number;
  text: string;
  subtext: string | null;
  type: string;
  required: boolean;
  options: SurveyOption[];
}

export interface SurveySection {
  id: string;
  name: string;
  theme: string;
  color: string;
  weight: number;
  order: number;
  description: string;
  questions: SurveyQuestion[];
}

export interface Survey {
  id: string;
  name: string;
  description: string;
  scored: boolean;
  sections: SurveySection[];
}

export interface SurveyResponse {
  id: string;
  targetId: string;
  surveyId: string;
  submittedAt: string;
  score: number | null;
  level: "Low" | "Medium" | "High" | null;
  sectionValues: Record<string, number>;
  answers: Record<string, string>;
}

/** El cuestionario de riesgo de minOS 1.6; el de perfil (PDSurvey) no puntúa. */
export const RISK_SURVEY = "RASurvey";

/** Umbrales heredados (≤ 25 bajo, ≤ 50 medio), los mismos que usa el backend. La etiqueta va en español: t(). */
export function riskLevel(score: number) {
  if (score <= 25) return { label: msg("Riesgo bajo"), color: "#2e7d32" };
  if (score <= 50) return { label: msg("Riesgo medio"), color: "#c9a800" };
  return { label: msg("Riesgo alto"), color: "#d32f2f" };
}

export interface SourceStatus {
  source: string;
  configured: boolean;
  lastRunAt: string | null;
  lastMentionAt: string | null;
  mentionsLastDay: number;
  errors: { targetId: string; targetName: string; at: string | null; error: string }[];
  /** Avisos de feeds (p. ej. en pausa), uno por texto con los objetivos afectados; no cuentan como errores. */
  warnings: { text: string; targets: string[]; at: string | null }[];
}

export interface SourcesStatus {
  sources: SourceStatus[];
  channels: { channel: string; configured: boolean }[];
}

export type MatchStatus = "pending" | "confirmed" | "dismissed";

export interface ScreeningMatch {
  id: number;
  targetId: string;
  targetName: string | null;
  source: string;
  sourceName: string;
  category: string;
  categoryLabel: string;
  listedName: string;
  matchedName: string;
  score: number;
  strength: "possible" | "strong";
  reasons: string[];
  entry: {
    kind?: string; name?: string; aliases?: string[]; birthDates?: string[]; nationalities?: string[];
    identifiers?: string[]; programs?: string[]; listedOn?: string | null; status?: string | null;
    url?: string | null; notes?: string | null;
  };
  status: MatchStatus;
  active: boolean;
  firstSeenAt: string;
  lastSeenAt: string;
  reviewedAt: string | null;
  reviewedByEmail: string | null;
  reviewNote: string | null;
}

export interface Screening {
  targetId: string;
  status: "not_screened" | "clear" | "possible" | "confirmed";
  screenedAt: string | null;
  pending: number;
  confirmed: number;
  matches: ScreeningMatch[];
  lists: number;
  disclaimer: string;
}

export interface Watchlist {
  slug: string;
  name: string;
  publisher: string | null;
  category: string;
  categoryLabel: string;
  custom: boolean;
  enabled: boolean;
  configured: boolean;
  infoUrl: string | null;
  license: string | null;
  entryCount: number;
  lastCheckedAt: string | null;
  lastChangedAt: string | null;
  lastError: string | null;
  uploadedBy: string | null;
  /** Verificación diaria de la fuente (listas oficiales): "ok" o "problema"; el detalle trae un problema por línea. */
  healthStatus: "ok" | "problema" | null;
  healthDetail: string | null;
  healthCheckedAt: string | null;
}

export type UploadMode = "full" | "update";

export interface UploadResult {
  slug: string;
  mode: UploadMode;
  uploadId: number | null;
  rows: number;
  entries: number;
  added: number;
  /** Incluye los cambios de estatus. */
  changed: number;
  statusChanged: number;
  unchanged: number;
  removed: number;
}

export interface WatchlistUpload extends Omit<UploadResult, "slug" | "uploadId"> {
  id: number;
  fileName: string | null;
  at: string;
  uploadedBy: string | null;
}

export type EntryChangeKind = "added" | "status" | "changed" | "removed";

export interface EntryChange {
  at: string;
  change: EntryChangeKind;
  name: string;
  fields: Record<string, [unknown, unknown]>;
  fileName: string | null;
  mode: UploadMode | null;
}

export const uploadChangesCsvUrl = (uploadId: number) => `${API_URL}/api/watchlists/uploads/${uploadId}/changes.csv`;

// Las etiquetas de estas tablas van en español; se muestran con t(TABLA[llave]).
export const WATCHLIST_CATEGORIES: Record<string, string> = {
  pep: msg("Persona políticamente expuesta"), sanctions: msg("Sanciones"), tax: msg("Fiscal (SAT)"),
  debarment: msg("Inhabilitación"), vulnerable: msg("Actividad vulnerable"), other: msg("Otra"),
};

export const SOURCE_LABEL: Record<string, string> = {
  rss: msg("Noticias"), x: "X", youtube: "YouTube", bluesky: "Bluesky", "bluesky-live": msg("Bluesky en vivo"), reddit: "Reddit",
  facebook: "Facebook", instagram: "Instagram", demo: msg("Demo"),
};

export type Role = "viewer" | "analyst" | "admin";

export interface User {
  id: string | null;
  email: string;
  name: string;
  role: Role;
  roleLabel: string;
  active: boolean;
  lastLoginAt?: string | null;
}

export interface Me extends User {
  authMode: "local" | "off";
  /** Tras este lapso sin actividad se cierra la sesión (se avisa antes). null = nunca. */
  idleTimeoutSeconds?: number | null;
  /** Idioma guardado en la cuenta; null = no ha elegido. */
  language?: "es" | "en" | "fr" | null;
}

export interface AuditEvent {
  id: number;
  at: string;
  actorId: string | null;
  actorEmail: string | null;
  actorRole: Role | null;
  action: string;
  actionLabel: string;
  success: boolean;
  entityType: "user" | "target" | "watchlist" | null;
  entityId: string | null;
  entityLabel: string | null;
  /** Campo → [antes, después]. */
  changes: Record<string, [unknown, unknown]> | null;
  detail: Record<string, unknown> | null;
  ip: string | null;
  userAgent: string | null;
}

export interface AuditPage {
  events: AuditEvent[];
  nextBefore: number | null;
  actions: Record<string, string>;
}

export interface AuditFilters {
  action?: string;
  actor?: string;
  entityType?: string;
  entityId?: string;
  success?: boolean;
  since?: string;
  until?: string;
  q?: string;
}

export function auditQuery(filters: AuditFilters, extra: Record<string, string | number | undefined> = {}) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...filters, ...extra })) {
    if (v !== undefined && v !== "") params.set(k, String(v));
  }
  return params.toString();
}

export const auditCsvUrl = (filters: AuditFilters) => `${API_URL}/api/audit/export.csv?${auditQuery(filters)}`;

export const ROLE_LABEL: Record<Role, string> = { viewer: msg("Lector"), analyst: msg("Analista"), admin: msg("Administrador") };
const ROLE_RANK: Record<Role, number> = { viewer: 0, analyst: 1, admin: 2 };
export const can = (user: Pick<User, "role">, role: Role) => ROLE_RANK[user.role] >= ROLE_RANK[role];

/** La sesión venció o se cerró en otro lado: el tablero vuelve a la pantalla de inicio de sesión. */
export const UNAUTHORIZED_EVENT = "minos:unauthorized";

export class ApiError extends Error {
  constructor(public status: number, message: string, public body?: unknown) {
    super(message);
  }
}

const FIELD_LABEL: Record<string, string> = {
  name: msg("El nombre"), category: msg("El tipo"), csv: msg("El archivo"), note: msg("La nota"), reason: msg("El motivo"),
  birthDate: msg("La fecha de nacimiento"), email: msg("El correo"), password: msg("La contraseña"),
};

/** Los 422 de validación llegan como lista ({loc, type, ctx}); se traduce el primero a una frase. */
function validationMessage(errors: { loc?: (string | number)[]; type?: string; msg?: string; ctx?: Record<string, unknown> }[]) {
  const e = errors[0];
  if (!e) return null;
  const key = String(e.loc?.at(-1) ?? "");
  const field = FIELD_LABEL[key] ? translate(FIELD_LABEL[key])
    : key && key !== "body" ? translate("El campo «{key}»", { key }) : translate("Los datos enviados");
  const n = (v: unknown) => new Intl.NumberFormat(locale()).format(Number(v));
  switch (e.type) {
    case "missing": return translate("{field} es obligatorio.", { field });
    case "string_too_short": return Number(e.ctx?.min_length) <= 1 ? translate("{field} está vacío.", { field })
      : translate("{field} es muy corto (mínimo {n} caracteres).", { field, n: n(e.ctx?.min_length) });
    case "string_too_long": return translate("{field} es muy grande (máximo {n} caracteres).", { field, n: n(e.ctx?.max_length) });
    case "string_pattern_mismatch": return translate("{field} no tiene el formato esperado.", { field });
    case "literal_error": return translate("{field} no es una opción válida.", { field });
    case "json_invalid": return translate("Los datos enviados no son válidos.");
    default: return `${field}: ${e.msg ?? translate("valor no válido")}.`;
  }
}

/** Todas las llamadas llevan la cookie de sesión (HttpOnly; el JavaScript del tablero no la ve). */
async function request<T>(path: string, init: RequestInit & { json?: unknown } = {}): Promise<T> {
  const { json, ...rest } = init;
  const res = await fetch(`${API_URL}${path}`, {
    cache: "no-store",
    credentials: "include",
    ...rest,
    headers: json === undefined ? rest.headers : { "content-type": "application/json", ...rest.headers },
    body: json === undefined ? rest.body : JSON.stringify(json),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    if (res.status === 401 && !path.startsWith("/api/auth/")) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    const detail = body?.detail;
    // Los mensajes del servidor vienen en español; se traducen al idioma del tablero.
    const message = typeof detail === "string" ? translateApi(detail)
      : Array.isArray(detail) ? validationMessage(detail) ?? `Error ${res.status}`
      : detail?.message ? translateApi(detail.message) : `Error ${res.status}`;
    throw new ApiError(res.status, message, body);
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

const get = <T,>(path: string) => request<T>(path);

export type Granularity = "month" | "year";
/** Por día solo se ve el historial de un objetivo. */
export type HistoryGranularity = Granularity | "day";

export type GeoMethod = "geotag" | "profile" | "community" | "outlet" | "text";
/** "origin": de dónde es quien publica. "text": de qué lugar habla la mención. */
export type GeoBasis = "all" | "origin" | "text";

export const GEO_METHOD_LABEL: Record<GeoMethod, string> = {
  geotag: msg("Geoetiqueta"), profile: msg("Perfil del autor"), community: msg("Comunidad"), outlet: msg("Sede del medio"),
  text: msg("Lugar mencionado"),
};

export interface GeoArea { code: string; name: string; count: number; negative: number }

export interface GeoPlace {
  name: string;
  country: string;
  region: string | null;
  lat: number;
  lon: number;
  precision: "point" | "city" | "region" | "country";
  count: number;
  negative: number;
}

export interface GeoOverview {
  since: string;
  until: string;
  basis: GeoBasis;
  total: number;
  located: number;
  byMethod: { method: GeoMethod; count: number }[];
  bySource: { source: string; total: number; located: number }[];
  countries: GeoArea[];
  /** Solo estados de México. */
  regions: GeoArea[];
  places: GeoPlace[];
  /** Menciones guardadas antes del mapa que todavía no se intentan ubicar. */
  pending: number;
}

export interface TopicTerm {
  term: string;
  kind: "word" | "phrase" | "hashtag";
  /** En cuántas menciones aparece. */
  count: number;
  positive: number;
  negative: number;
}

export interface TopicsOverview {
  days: number;
  /** Menciones del periodo; si `analyzed` es menor, se leyeron las más recientes. */
  total: number;
  analyzed: number;
  terms: TopicTerm[];
}

export interface MentionsOverview {
  granularity: Granularity;
  timezone: string;
  /** "2026-01" por mes o "2026" por año; todos los del rango, con o sin datos. */
  periods: string[];
  ranking: {
    targetId: string; name: string; kind: TargetKind; enabled: boolean; mentions: number;
    positive: number; neutral: number; negative: number; severe: number; lastIndex: number | null;
  }[];
  byKind: { kind: TargetKind; targets: number; mentions: number; negative: number }[];
  mentionsByKind: { period: string; kind: TargetKind; count: number }[];
  mentionsByTarget: { period: string; targetId: string; count: number }[];
  riskByTarget: { period: string; targetId: string; avg: number; max: number }[];
  riskByKind: { period: string; kind: TargetKind; avg: number }[];
}

export interface SentimentCount {
  mentions: number; positive: number; neutral: number; negative: number; severe: number;
}

export interface TargetHistory {
  target: { id: string; name: string; kind: TargetKind; enabled: boolean };
  granularity: HistoryGranularity;
  timezone: string;
  /** Todos los del rango, con o sin menciones. */
  periods: (SentimentCount & { period: string })[];
  totals: SentimentCount;
  bySource: (SentimentCount & { source: string })[];
  /** Solo periodos con cálculos; el índice es de todos los medios aunque se filtre por uno. */
  risk: { period: string; avg: number; max: number }[];
  lastIndex: number | null;
}

export interface HistoryFilters {
  granularity: HistoryGranularity;
  since?: string;
  /** Solo por día. */
  days?: number;
  source?: string;
}

export interface OverviewFilters {
  granularity: Granularity;
  since?: string;
  until?: string;
  kind?: TargetKind | "";
  source?: string;
  top?: number;
  includeInactive?: boolean;
}

function overviewQuery(f: OverviewFilters | HistoryFilters) {
  const params = new URLSearchParams({ granularity: f.granularity });
  for (const [k, v] of Object.entries(f)) {
    if (k !== "granularity" && v !== undefined && v !== "" && v !== false) params.set(k, String(v));
  }
  return params.toString();
}

export const api = {
  targets: () => get<Target[]>("/api/targets"),
  target: (id: string) => get<Target>(`/api/targets/${id}`),
  searchTargets: (p: TargetSearchParams, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(p)) if (v !== undefined && v !== "") params.set(k, String(v));
    return request<TargetSearch>(`/api/targets/search?${params}`, { signal });
  },
  mentionsOverview: (f: OverviewFilters) => get<MentionsOverview>(`/api/analytics/mentions?${overviewQuery(f)}`),
  targetHistory: (id: string, f: HistoryFilters) => get<TargetHistory>(`/api/analytics/targets/${id}/history?${overviewQuery(f)}`),
  risk: (id: string, hours = 24 * 7) => get<Risk[]>(`/api/targets/${id}/risk?hours=${hours}`),
  mentions: (id: string, limit = 40) => get<Mention[]>(`/api/targets/${id}/mentions?limit=${limit}`),
  breakdown: (id: string, hours = 24) => get<Breakdown>(`/api/targets/${id}/breakdown?hours=${hours}`),
  alerts: (id: string) => get<Alert[]>(`/api/targets/${id}/alerts`),
  survey: (surveyId: string) => get<Survey>(`/api/surveys/${surveyId}`),
  surveyResponses: (id: string, surveyId: string, limit = 10) =>
    get<SurveyResponse[]>(`/api/targets/${id}/survey-responses?surveyId=${surveyId}&limit=${limit}`),
  submitSurvey: (id: string, surveyId: string, answers: Record<string, string>) =>
    request<SurveyResponse>(`/api/targets/${id}/survey-responses`, { method: "POST", json: { surveyId, answers } }),
  sources: () => get<SourcesStatus>("/api/sources"),
  createTarget: (input: TargetInput) => request<Target>("/api/targets", { method: "POST", json: input }),
  updateTarget: (t: TargetInput & { id: string }) => request<Target>(`/api/targets/${t.id}`, { method: "PUT", json: t }),
  deactivateTarget: (id: string, reason: string) =>
    request<Target>(`/api/targets/${id}/deactivate`, { method: "POST", json: { reason } }),
  reactivateTarget: (id: string) => request<Target>(`/api/targets/${id}/reactivate`, { method: "POST" }),
  deleteTarget: (id: string) => request<void>(`/api/targets/${id}`, { method: "DELETE" }),

  geo: (id: string, days: number, basis: GeoBasis, source = "") =>
    get<GeoOverview>(`/api/targets/${id}/geo?${new URLSearchParams({ days: String(days), basis, ...(source ? { source } : {}) })}`),
  topics: (id: string, days: number, sentiment: Sentiment | "" = "", limit = 80) =>
    get<TopicsOverview>(`/api/targets/${id}/topics?${new URLSearchParams({ days: String(days), limit: String(limit), ...(sentiment ? { sentiment } : {}) })}`),
  locatePending: (id: string) => request<{ reviewed: number }>(`/api/targets/${id}/geo/locate`, { method: "POST" }),

  correctSentiment: (mentionId: string, sentiment: Sentiment) =>
    request<Mention>(`/api/mentions/${mentionId}/sentiment`, { method: "POST", json: { sentiment } }),

  screening: (id: string) => get<Screening>(`/api/targets/${id}/screening`),
  matches: (status: MatchStatus = "pending") => get<ScreeningMatch[]>(`/api/screening/matches?status=${status}`),
  reviewMatch: (id: number, decision: MatchStatus, note: string) =>
    request<ScreeningMatch>(`/api/screening/matches/${id}/review`, { method: "POST", json: { decision, note } }),
  watchlists: () => get<Watchlist[]>("/api/watchlists"),
  // El archivo va tal cual (sin JSON): el servidor detecta UTF-8, Windows-1252 o UTF-16 y aguanta listas de cientos de MB.
  // mode "update": archivo de actualizaciones (solo altas y cambios); no borra a quien no viene en el archivo.
  uploadWatchlist: (name: string, category: string, file: File, mode: UploadMode = "full") =>
    request<UploadResult>(
      `/api/watchlists/custom/file?${new URLSearchParams({ name, category, mode, fileName: file.name })}`,
      { method: "POST", body: file, headers: { "content-type": "application/octet-stream" } }),
  watchlistUploads: (slug: string) => get<WatchlistUpload[]>(`/api/watchlists/custom/${slug}/uploads`),
  matchHistory: (matchId: number) => get<EntryChange[]>(`/api/screening/matches/${matchId}/history`),
  deleteWatchlist: (slug: string) => request<void>(`/api/watchlists/custom/${slug}`, { method: "DELETE" }),
  // Verifica ahora las fuentes de las listas oficiales (el worker lo hace solo una vez al día). Solo administradores.
  checkWatchlistSources: () => request<{ slug: string; status: string; problems: string[] }[]>("/api/watchlists/health", { method: "POST" }),

  me: () => get<Me>("/api/auth/me"),
  login: (email: string, password: string) => request<Me>("/api/auth/login", { method: "POST", json: { email, password } }),
  logout: (reason?: "idle") => request<void>("/api/auth/logout", { method: "POST", json: reason ? { reason } : undefined }),
  /** La persona está usando el tablero; mantiene viva la sesión. */
  activity: () => request<void>("/api/auth/activity", { method: "POST" }),
  /** Guarda el idioma en la cuenta (con el inicio de sesión apagado no hace nada). */
  savePreferences: (prefs: { language: "es" | "en" | "fr" }) =>
    request<void>("/api/auth/preferences", { method: "PUT", json: prefs }),
  changePassword: (currentPassword: string, newPassword: string) =>
    request<void>("/api/auth/password", { method: "POST", json: { currentPassword, newPassword } }),
  /** ¿Olvidaste tu contraseña?: responde igual exista o no la cuenta. */
  requestPasswordReset: (email: string) =>
    request<{ message: string }>("/api/auth/password-reset/request", { method: "POST", json: { email } }),
  checkPasswordReset: (token: string) =>
    request<{ email: string; expiresAt: string }>("/api/auth/password-reset/check", { method: "POST", json: { token } }),
  confirmPasswordReset: (token: string, newPassword: string) =>
    request<void>("/api/auth/password-reset/confirm", { method: "POST", json: { token, newPassword } }),

  users: () => get<User[]>("/api/users"),
  createUser: (input: { email: string; name: string; role: Role; password: string }) =>
    request<User>("/api/users", { method: "POST", json: input }),
  updateUser: (id: string, changes: Partial<{ name: string; role: Role; active: boolean; password: string }>) =>
    request<User>(`/api/users/${id}`, { method: "PATCH", json: changes }),
  deleteUser: (id: string) => request<void>(`/api/users/${id}`, { method: "DELETE" }),
  /** Enlace para que la cuenta elija una contraseña nueva (sirve una vez); el administrador se lo hace llegar. */
  resetLink: (id: string) => request<{ url: string; expiresAt: string }>(`/api/users/${id}/reset-link`, { method: "POST" }),

  audit: (filters: AuditFilters, before?: number, limit = 100) =>
    get<AuditPage>(`/api/audit?${auditQuery(filters, { before, limit })}`),
};

export const KIND_LABEL: Record<TargetKind, string> = {
  Person: msg("Persona"),
  Company: msg("Empresa"),
  Institution: msg("Institución"),
  GovernmentArea: msg("Área de gobierno"),
  Country: msg("País"),
};
