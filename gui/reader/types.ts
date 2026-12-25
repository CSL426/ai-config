export type PageKind = "note" | "handoff" | "journal";

export interface PageMeta {
  id: string;
  source: string;
  path: string;
  kind: PageKind;
  group: string;
  title: string;
  name: string;
  summary: string;
  updated: string | null;
  bytes: number;
}

export interface IndexData {
  version: number;
  generated: string;
  withheld: number;
  pages: PageMeta[];
}

export interface SearchData {
  version: number;
  texts: Record<string, string>;
}

export type RouteState =
  | { view: "home" }
  | { view: "page"; id: string; heading?: string };

export class AuthExpiredError extends Error {
  constructor(message = "登入已過期，請重新整理頁面。") {
    super(message);
    this.name = "AuthExpiredError";
  }
}

export class FetchFailureError extends Error {
  readonly status?: number;
  constructor(message: string, status?: number) {
    super(message);
    this.name = "FetchFailureError";
    this.status = status;
  }
}
