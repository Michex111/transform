import { afterEach, describe, expect, it, vi } from "vitest";

const ABSOLUTE_API_BASE = "https://transform-api-7b3g.onrender.com/api";

const fencrMocks = vi.hoisted(() => ({
  encryptedBlobContainer: vi.fn(
    async (): Promise<"FENCR" | "TRENC" | null> => null,
  ),
  encryptFileToFencr: vi.fn(),
  fencrDataKeyToBase64: vi.fn(),
}));

const downloadMocks = vi.hoisted(() => ({
  saveBlob: vi.fn(),
}));

vi.mock("@/lib/fencr", () => fencrMocks);
vi.mock("@/lib/download", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/download")>();
  return { ...actual, saveBlob: downloadMocks.saveBlob };
});

/**
 * Load a fresh copy of the client module with `VITE_API_BASE_URL` stubbed.
 *
 * `API_BASE` — and therefore everything `resolveServerPath` and the SSE
 * helpers build — is computed once at module load, so each case needs its own
 * module instance. This is exactly the same-origin -> cross-origin switch the
 * SPA now makes between local dev (`/api`) and production (absolute origin).
 */
async function loadClient(apiBase?: string) {
  vi.resetModules();
  if (apiBase === undefined) {
    vi.unstubAllEnvs();
  } else {
    vi.stubEnv("VITE_API_BASE_URL", apiBase);
  }
  return await import("./client");
}

afterEach(() => {
  fencrMocks.encryptedBlobContainer.mockReset().mockResolvedValue(null);
  downloadMocks.saveBlob.mockReset();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe("API_BASE", () => {
  it("defaults to the same-origin /api prefix", async () => {
    const { API_BASE } = await loadClient();
    expect(API_BASE).toBe("/api");
  });

  it("honours an absolute origin and strips a trailing slash", async () => {
    const { API_BASE } = await loadClient(`${ABSOLUTE_API_BASE}/`);
    expect(API_BASE).toBe(ABSOLUTE_API_BASE);
  });
});

describe("resolveServerPath", () => {
  it("keeps a single /api prefix for the relative dev base", async () => {
    const { resolveServerPath } = await loadClient("/api");
    expect(resolveServerPath("/api/v1/files/7/stream")).toBe("/api/v1/files/7/stream");
  });

  it("rewrites server-relative paths onto the absolute API origin", async () => {
    const { resolveServerPath } = await loadClient(ABSOLUTE_API_BASE);
    // The backend emits `/api/...` paths (e.g. the file download stream).
    expect(resolveServerPath("/api/v1/files/7/stream")).toBe(
      `${ABSOLUTE_API_BASE}/v1/files/7/stream`,
    );
    // A path without the `/api` prefix still resolves against the API origin.
    expect(resolveServerPath("v1/files/7/stream")).toBe(
      `${ABSOLUTE_API_BASE}/v1/files/7/stream`,
    );
  });

  it("passes absolute URLs through untouched (presigned B2 downloads)", async () => {
    const { resolveServerPath } = await loadClient(ABSOLUTE_API_BASE);
    const presigned = "https://s3.us-west-004.backblazeb2.com/bucket/key?X-Amz-Signature=abc";
    expect(resolveServerPath(presigned)).toBe(presigned);
  });

  it("tolerates a trailing slash on the configured base", async () => {
    const { resolveServerPath } = await loadClient("/api/");
    expect(resolveServerPath("/api/v1/files/7/stream")).toBe("/api/v1/files/7/stream");
  });
});

describe("jobOutputFilename", () => {
  it("names the download after the produced object's extension", async () => {
    const { jobOutputFilename } = await loadClient();
    // A multi-page pdf -> png job is delivered as a zip of page images.
    expect(
      jobOutputFilename({
        input_file: "uploads/report.pdf",
        target_format: "png",
        output_file: "output/user/1/job/job-1/report.zip",
      }),
    ).toBe("report.zip");
  });

  it("falls back to the target format when no output key is stored yet", async () => {
    const { jobOutputFilename } = await loadClient();
    expect(
      jobOutputFilename({
        input_file: "uploads/report.pdf",
        target_format: "png",
        output_file: null,
      }),
    ).toBe("report.png");
  });

  it("keeps a plain target-format output name", async () => {
    const { jobOutputFilename } = await loadClient();
    expect(
      jobOutputFilename({
        input_file: "uploads/report.pdf",
        target_format: "jpg",
        output_file: "output/user/1/job/job-1/report.jpg",
      }),
    ).toBe("report.jpg");
  });

  it("defaults the stem when the input path is unknown", async () => {
    const { jobOutputFilename } = await loadClient();
    expect(jobOutputFilename({ input_file: null, target_format: "png" })).toBe("converted.png");
  });
});

describe("cross-origin request URLs", () => {
  it("builds the guest SSE URL against the absolute API origin", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 500, body: null });
    vi.stubGlobal("fetch", fetchMock);

    const { api, API_BASE } = await loadClient(ABSOLUTE_API_BASE);
    api.guestSubscribeToJob("job-1", "guest-token", {
      onProgress: () => {},
      onError: () => {},
      onDone: () => {},
    });

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][0]).toBe(
      `${API_BASE}/guest/events/jobs/job-1?guest_token=guest-token`,
    );
  });

  it("sends the Authorization header to the absolute API origin for authed SSE", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 500, body: null });
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => (key === "transform_access_token" ? "tok-123" : null),
      setItem: () => {},
      removeItem: () => {},
    });

    const { api, API_BASE } = await loadClient(ABSOLUTE_API_BASE);
    api.subscribeToJob("job-2", {
      onProgress: () => {},
      onError: () => {},
      onDone: () => {},
    });

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe(`${API_BASE}/v1/events/jobs/job-2`);
    expect((options as RequestInit).headers).toEqual({ Authorization: "Bearer tok-123" });
  });
});

describe("client-encryption fallback", () => {
  const originalFile = new Blob(["plain-text"], { type: "text/plain" });
  const encryptedFile = new Blob(["encrypted"], { type: "application/octet-stream" });

  afterEach(() => {
    fencrMocks.encryptFileToFencr.mockReset();
    fencrMocks.fencrDataKeyToBase64.mockReset();
  });

  it("uploads the original file after authenticated encryption fallback", async () => {
    fencrMocks.encryptFileToFencr.mockResolvedValue({
      encrypted: encryptedFile,
      dataKey: new Uint8Array(32),
    });
    fencrMocks.fencrDataKeyToBase64.mockReturnValue("encoded-key");

    const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/conversions/jobs") {
        const body = JSON.parse(options?.body as string);
        if (body.client_encrypted) {
          return jsonResponse(400, {
            detail: "Client-side encryption is not enabled on this deployment",
          });
        }
        return jsonResponse(201, {
          job_id: "job-1",
          status: "pending",
          source_format: "txt",
          target_format: "pdf",
          input_file: "notes.txt",
        });
      }
      if (url === "/api/uploads/sessions") {
        return jsonResponse(201, {
          upload_id: "upload-1",
          object_key: "uploads/notes.txt",
          upload_url: "https://storage.example/upload-1",
        });
      }
      return jsonResponse(200, {});
    });
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await api.convertWithFile("txt", "pdf", originalFile, "notes.txt");

    const put = fetchMock.mock.calls.find(([url]) => url === "https://storage.example/upload-1");
    expect(put?.[1]).toMatchObject({ method: "PUT" });
    expect((put?.[1] as RequestInit).body).toBe(originalFile);
  });

  it("uploads the original file after guest encryption fallback", async () => {
    fencrMocks.encryptFileToFencr.mockResolvedValue({
      encrypted: encryptedFile,
      dataKey: new Uint8Array(32),
    });
    fencrMocks.fencrDataKeyToBase64.mockReturnValue("encoded-key");

    const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/guest/conversions/jobs") {
        const body = JSON.parse(options?.body as string);
        if (body.client_encrypted) {
          return jsonResponse(400, {
            detail: "Client-side encryption is not enabled on this deployment",
          });
        }
        return jsonResponse(201, {
          job_id: "guest-job-1",
          guest_token: "guest-token",
          status: "pending",
          source_format: "txt",
          target_format: "pdf",
          input_file: "notes.txt",
        });
      }
      if (url === "/api/guest/uploads/sessions") {
        return jsonResponse(201, {
          upload_id: "guest-upload-1",
          object_key: "guest/notes.txt",
          upload_url: "https://storage.example/guest-upload-1",
        });
      }
      return jsonResponse(200, {});
    });
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await api.guestConvertWithFile("txt", "pdf", originalFile, "notes.txt");

    const put = fetchMock.mock.calls.find(
      ([url]) => url === "https://storage.example/guest-upload-1",
    );
    expect(put?.[1]).toMatchObject({ method: "PUT" });
    expect((put?.[1] as RequestInit).body).toBe(originalFile);
  });
});

/* ------------------------------------------------------------------ *
 * Email verification
 * ------------------------------------------------------------------ */

/** A minimal `Response` stand-in; only the fields the client reads. */
function jsonResponse(status: number, body: unknown, statusText = ""): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText,
    json: async () => body,
  } as unknown as Response;
}

/** A `Response` for the binary routes, which read `blob()` rather than `json()`. */
function blobResponse(blob: Blob, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    blob: async () => blob,
  } as unknown as Response;
}

/**
 * Route `fetch` by URL: the job lookup answers the given job JSON, everything
 * else (the pre-signed object it points at) answers `bytes`.
 */
function stubJobAndDownload(job: Record<string, unknown>, bytes: Blob) {
  const fetchMock = vi.fn(async (url: string) =>
    String(url).includes("/conversions/jobs/") ? jsonResponse(200, job) : blobResponse(bytes),
  );
  vi.stubGlobal("fetch", fetchMock);
  stubLocalStorage();
  return fetchMock;
}

/** `api.request` reads the token from localStorage on every call. */
function stubLocalStorage() {
  vi.stubGlobal("localStorage", {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  });
}

describe("email verification client", () => {
  it("POSTs the token to /users/verify-email", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(200, { ok: true, already_verified: false, username: "ada", message: "Done." }),
      );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.verifyEmail("tok-abc");

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/users/verify-email");
    expect((options as RequestInit).method).toBe("POST");
    expect(JSON.parse((options as RequestInit).body as string)).toEqual({ token: "tok-abc" });
    expect(result.ok).toBe(true);
    expect(result.username).toBe("ada");
  });

  it("POSTs the address to /users/resend-verification", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(202, { message: "On its way." }));
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.resendVerification("ada@example.com");

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/users/resend-verification");
    expect(JSON.parse((options as RequestInit).body as string)).toEqual({
      email: "ada@example.com",
    });
    // 202 is a success: the endpoint must not reveal whether the address exists.
    expect(result.message).toBe("On its way.");
  });

  it("turns a structured detail into an ApiError carrying the code and fields", async () => {
    // Without this the sign-in page cannot tell "unverified" apart from a bad
    // password, and has no address to offer a resend to.
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(403, {
        detail: {
          code: "EMAIL_NOT_VERIFIED",
          email: "ada@example.com",
          message: "Your email address is not verified yet.",
        },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api, ApiError } = await loadClient();
    await expect(api.login("ada", "Sup3rSecret!")).rejects.toMatchObject({
      name: "ApiError",
      status: 403,
      code: "EMAIL_NOT_VERIFIED",
    });

    const err = await api.login("ada", "Sup3rSecret!").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as Error).message).toBe("Your email address is not verified yet.");
    expect((err as { details?: Record<string, unknown> }).details?.email).toBe("ada@example.com");
  });

  it("never renders a structured detail as '[object Object]'", async () => {
    // The regression this guards: reading only the string shape turned a
    // structured error into the literal text "[object Object]".
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(400, { detail: { code: "SOMETHING", message: "Readable text." } }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = await api.verifyEmail("tok").catch((e: unknown) => e);

    expect((err as Error).message).toBe("Readable text.");
    expect((err as Error).message).not.toContain("object Object");
  });

  it("keeps a plain string detail readable", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(400, { detail: "Plain message." }));
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api, ApiError } = await loadClient();
    const err = await api.verifyEmail("tok").catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect((err as Error).message).toBe("Plain message.");
    expect((err as { code?: string }).code).toBeUndefined();
  });

  it("joins a 422 validation detail array into one message", async () => {
    // Deliberately the *fragment* shape: this is what the API used to send, and
    // what a proxy or an older API can still return. Fragments are joined with a
    // comma; sentences are joined as sentences (see the tests below).
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(422, { detail: [{ msg: "token must not be empty" }, { msg: "too long" }] }),
      );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = await api.verifyEmail("").catch((e: unknown) => e);

    expect((err as Error).message).toBe("token must not be empty, too long");
  });

  it("keeps the API's per-field messages apart so a form can place them", async () => {
    // The API's own handler writes these (src/presentation/api/validation_errors.py):
    // they name the field rather than the Python type, and `loc` is what ties a
    // message to an input.
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(422, {
        detail: [
          {
            loc: ["body", "username"],
            type: "string_too_short",
            msg: "Username must be at least 3 characters.",
          },
        ],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = (await api.verifyEmail("tok").catch((e: unknown) => e)) as {
      message: string
      validationErrors?: { loc: (string | number)[]; msg: string }[]
    };

    expect(err.message).toBe("Username must be at least 3 characters.");
    expect(err.validationErrors).toEqual([
      { loc: ["body", "username"], type: "string_too_short", msg: "Username must be at least 3 characters." },
    ]);
  });

  it("joins several sentence messages without a stray comma", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(422, {
        detail: [
          { loc: ["body", "username"], msg: "Username is required." },
          { loc: ["body", "email"], msg: "Email is required." },
        ],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = await api.verifyEmail("tok").catch((e: unknown) => e);

    expect((err as Error).message).toBe("Username is required. Email is required.");
    expect((err as Error).message).not.toContain(".,");
  });

  it("reports no validation errors for the other detail shapes", async () => {
    // A structured detail is not a validation array, and `validationErrors` must
    // stay undefined rather than becoming an empty array a form would inspect.
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(403, { detail: { code: "EMAIL_NOT_VERIFIED", message: "Verify first." } }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = (await api.login("ada", "Sup3rSecret!").catch((e: unknown) => e)) as {
      validationErrors?: unknown
    };

    expect(err.validationErrors).toBeUndefined();
  });

  it("falls back to the status text when the error body is not JSON", async () => {
    // A proxy's HTML 502 must not surface as a JSON parse error.
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 502,
      statusText: "Bad Gateway",
      json: async () => {
        throw new SyntaxError("Unexpected token <");
      },
    } as unknown as Response);
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = await api.verifyEmail("tok").catch((e: unknown) => e);

    expect((err as Error).message).toBe("Bad Gateway");
  });

  it("falls back to the supplied default when there is no detail or status text", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(401, {}, ""));
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = await api.login("ada", "wrong").catch((e: unknown) => e);

    expect((err as Error).message).toBe("Invalid credentials");
  });
});

/* ------------------------------------------------------------------ *
 * Password reset
 * ------------------------------------------------------------------ */

describe("password reset client", () => {
  it("POSTs the address to /users/forgot-password", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(202, {
        message:
          "If an account with that email address exists, we've sent instructions for resetting your password.",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.forgotPassword("ada@example.com");

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/users/forgot-password");
    expect((options as RequestInit).method).toBe("POST");
    expect(JSON.parse((options as RequestInit).body as string)).toEqual({
      email: "ada@example.com",
    });
    // 202 is a success for any address, so the caller gets the same message an
    // existing and a non-existing account would.
    expect(result.message).toContain("If an account with that email address exists");
  });

  it("POSTs the token and the new password to /users/reset-password", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(200, {
        ok: true,
        username: "ada",
        message: "Your password has been updated. Sign in with your new password.",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.resetPassword({ token: "tok-abc", new_password: "Sup3rSecret!" });

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/users/reset-password");
    expect((options as RequestInit).method).toBe("POST");
    // snake_case on the wire, exactly as the endpoint declares it.
    expect(JSON.parse((options as RequestInit).body as string)).toEqual({
      token: "tok-abc",
      new_password: "Sup3rSecret!",
    });
    expect(result.ok).toBe(true);
    expect(result.username).toBe("ada");
  });

  it("surfaces the plain-string 400 detail as the error message", async () => {
    // A dead token is not a network fault: the caller has to be able to show
    // the server's explanation and offer a new link, so the message and status
    // must survive the round trip.
    const detail =
      "This password reset link is invalid or has expired. Request a new one and try again.";
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(400, { detail }));
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api, ApiError } = await loadClient();
    const err = await api
      .resetPassword({ token: "spent", new_password: "Sup3rSecret!" })
      .catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect((err as Error).message).toBe(detail);
    expect((err as { status: number }).status).toBe(400);
  });
});

/* ------------------------------------------------------------------ *
 * Conversion output
 * ------------------------------------------------------------------ */

/** The `.zip` bytes a multi-page `pdf -> jpg` job really produces. */
const ZIP_BYTES = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], {
  type: "application/zip",
});

function completedJob(overrides: Record<string, unknown> = {}) {
  return {
    job_id: "job-1",
    status: "COMPLETED",
    source_format: "pdf",
    target_format: "jpg",
    input_file: "uploads/report.pdf",
    output_file: "output/user/1/job/job-1/report.zip",
    download_url: "https://s3.example.com/bucket/report.zip?X-Amz-Signature=abc",
    ...overrides,
  };
}

describe("fetchConversionOutput", () => {
  it("names the output after the produced .zip, not the target format", async () => {
    // The regression: a multi-page pdf -> jpg job's bytes are a zip, so naming
    // them "report.jpg" makes the upload's magic-byte validator reject them.
    stubJobAndDownload(completedJob(), ZIP_BYTES);

    const { api } = await loadClient();
    const { blob, filename } = await api.fetchConversionOutput("job-1");

    expect(filename).toBe("report.zip");
    expect(filename.endsWith(".jpg")).toBe(false);
    expect(blob).toBe(ZIP_BYTES);
  });

  it("falls back to the target format when the job has no output key yet", async () => {
    stubJobAndDownload(
      completedJob({
        output_file: null,
        download_url: "https://s3.example.com/bucket/report.jpg?X-Amz-Signature=abc",
      }),
      ZIP_BYTES,
    );

    const { api } = await loadClient();
    const { filename } = await api.fetchConversionOutput("job-1");

    expect(filename).toBe("report.jpg");
  });

  it("keeps fetchConversionOutputBlob resolving to the same bytes", async () => {
    stubJobAndDownload(completedJob(), ZIP_BYTES);

    const { api } = await loadClient();
    const blob = await api.fetchConversionOutputBlob("job-1");

    expect(blob).toBe(ZIP_BYTES);
  });
});

describe("fetchLibraryFileBlob", () => {
  it("falls back to the authenticated stream when a presigned URL returns ciphertext", async () => {
    const encrypted = new Blob(["FENCR encrypted bytes"]);
    const plaintext = new Blob(["%PDF-1.7 plaintext"]);
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/files/file-1/download") {
        return jsonResponse(200, {
          download_url: "https://storage.example/file-1?signature=abc",
          expires_in_seconds: 900,
        });
      }
      if (url.startsWith("https://storage.example/")) return blobResponse(encrypted);
      if (url === "/api/v1/files/file-1/stream") return blobResponse(plaintext);
      throw new Error(`Unexpected URL ${url}`);
    });
    fencrMocks.encryptedBlobContainer
      .mockResolvedValueOnce("FENCR")
      .mockResolvedValueOnce(null);
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.fetchLibraryFileBlob("file-1");

    expect(result).toBe(plaintext);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/files/file-1/stream");
  });

  it("rejects ciphertext from the streaming endpoint instead of caching it", async () => {
    const encrypted = new Blob(["TRENC encrypted bytes"]);
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/files/file-1/download") {
        return jsonResponse(200, {
          download_url: "/api/v1/files/file-1/stream",
          expires_in_seconds: 900,
        });
      }
      return blobResponse(encrypted);
    });
    fencrMocks.encryptedBlobContainer.mockResolvedValue("TRENC");
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await expect(api.fetchLibraryFileBlob("file-1")).rejects.toThrow(
      "TRENC encrypted file could not be decrypted",
    );
  });
});

describe("download actions", () => {
  const encrypted = new Blob(["FENCR encrypted bytes"]);
  const plaintext = new Blob(["%PDF-1.7 plaintext"]);

  it("downloads a library file through the stream when the presigned URL returns ciphertext", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/files/file-1/download") {
        return jsonResponse(200, {
          download_url: "https://storage.example/file-1?signature=abc",
          expires_in_seconds: 900,
        });
      }
      if (url.startsWith("https://storage.example/")) return blobResponse(encrypted);
      if (url === "/api/v1/files/file-1/stream") return blobResponse(plaintext);
      throw new Error(`Unexpected URL ${url}`);
    });
    fencrMocks.encryptedBlobContainer
      .mockResolvedValueOnce("FENCR")
      .mockResolvedValueOnce(null);
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await api.downloadLibraryFile("file-1", "report.pdf");

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/files/file-1/stream");
    expect(downloadMocks.saveBlob).toHaveBeenCalledWith(plaintext, "report.pdf");
  });

  it("downloads a conversion output through the stream when the presigned URL returns ciphertext", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/conversions/jobs/job-1") {
        return jsonResponse(200, completedJob())
      }
      if (url.startsWith("https://s3.example.com/")) return blobResponse(encrypted)
      if (url === "/api/conversions/jobs/job-1/download") return blobResponse(plaintext)
      throw new Error(`Unexpected URL ${url}`)
    });
    fencrMocks.encryptedBlobContainer
      .mockResolvedValueOnce("TRENC")
      .mockResolvedValueOnce(null);
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await api.downloadConvertedFile("job-1", "report.zip");

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[2][0]).toBe("/api/conversions/jobs/job-1/download");
    expect(downloadMocks.saveBlob).toHaveBeenCalledWith(plaintext, "report.zip");
  });

  it("downloads a guest output through the guest stream when the presigned URL returns ciphertext", async () => {
    const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.startsWith("https://storage.example/")) return blobResponse(encrypted);
      if (
        url ===
        "/api/guest/conversions/jobs/guest-job-1/download?guest_token=guest-token"
      ) {
        expect(options).toBeUndefined();
        return blobResponse(plaintext);
      }
      throw new Error(`Unexpected URL ${url}`);
    });
    fencrMocks.encryptedBlobContainer
      .mockResolvedValueOnce("FENCR")
      .mockResolvedValueOnce(null);
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await api.guestDownload({
      job_id: "guest-job-1",
      download_url: "https://storage.example/guest-output?signature=abc",
      input_file: "notes.txt",
      output_file: "out/guest/output.pdf",
      target_format: "pdf",
      guest_token: "guest-token",
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toBe(
      "/api/guest/conversions/jobs/guest-job-1/download?guest_token=guest-token",
    );
    expect(downloadMocks.saveBlob).toHaveBeenCalledWith(plaintext, "notes.pdf");
  });

  it("refuses ciphertext even from the streaming download endpoint", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/files/file-1/download") {
        return jsonResponse(200, {
          download_url: "/api/v1/files/file-1/stream",
          expires_in_seconds: 900,
        });
      }
      return blobResponse(encrypted);
    });
    fencrMocks.encryptedBlobContainer.mockResolvedValue("TRENC");
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    await expect(api.downloadLibraryFile("file-1", "report.pdf")).rejects.toThrow(
      "TRENC encrypted file could not be decrypted for download",
    );
    expect(downloadMocks.saveBlob).not.toHaveBeenCalled();
  });
});

/* ------------------------------------------------------------------ *
 * Assistant deletions
 * ------------------------------------------------------------------ */

describe("assistantResolveDeletion", () => {
  it("POSTs the file id and the decision to the conversation's deletions route", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(200, { file_id: "f1", file_name: "report.pdf", state: "deleted" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.assistantResolveDeletion("c1", { file_id: "f1", approve: true });

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/v1/assistant/conversations/c1/deletions");
    expect((options as RequestInit).method).toBe("POST");
    expect(JSON.parse((options as RequestInit).body as string)).toEqual({
      file_id: "f1",
      approve: true,
    });
    expect(result).toEqual({ file_id: "f1", file_name: "report.pdf", state: "deleted" });
  });

  it("sends approve:false for the keep path", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(200, { file_id: "f1", file_name: "report.pdf", state: "cancelled" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const result = await api.assistantResolveDeletion("c1", { file_id: "f1", approve: false });

    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toEqual({
      file_id: "f1",
      approve: false,
    });
    expect(result.state).toBe("cancelled");
  });

  it("surfaces a 404 DELETION_NOT_FOUND as a typed ApiError", async () => {
    // FastAPI serialises an HTTPException's `detail` verbatim, so the code lives
    // inside it — the shape the card branches on to decide between "resolved" and
    // "retry".
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(404, { detail: { code: "DELETION_NOT_FOUND", message: "No pending deletion" } }),
    );
    vi.stubGlobal("fetch", fetchMock);
    stubLocalStorage();

    const { api } = await loadClient();
    const err = (await api
      .assistantResolveDeletion("c1", { file_id: "f1", approve: true })
      .catch((e: unknown) => e)) as { code?: string; status?: number };

    expect(err.status).toBe(404);
    expect(err.code).toBe("DELETION_NOT_FOUND");
  });
});
