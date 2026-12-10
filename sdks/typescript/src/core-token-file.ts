/**
 * Per-user token file for a core this SDK started.
 *
 * When bindufy() spawns a core it makes up a per-launch token. A second
 * agent of the same user on the same machine finds that core already
 * listening and needs the token to register with it. Once its core is up
 * (and answers to that token), the spawning SDK writes
 * `{"pid": <core pid>, "token": ...}` to `~/.bindu/core-<port>.token`
 * (directory created 0700 if missing, file 0600, created exclusively, never
 * through a symlink) and removes it when it exits. A second SDK uses it only
 * if it is a regular file owned by the current user, not readable by anyone
 * else, and its core pid is still alive. A user-supplied GRPC__TOKEN is
 * never written. The token is never logged.
 *
 * This is an internal module.
 */

import * as fs from "fs";
import * as os from "os";
import * as path from "path";

/** Path of the token file for the core on `port`. */
export function coreTokenPath(port: number, home: string = os.homedir()): string {
  return path.join(home, ".bindu", `core-${port}.token`);
}

/** Identifies the file we wrote, so we only ever remove our own. */
export interface CoreTokenFile {
  path: string;
  dev: number;
  ino: number;
  /** What we wrote: an inode number can be reused once a file is deleted. */
  contents: string;
}

/** Contents of a token file. */
export interface CoreTokenRecord {
  pid: number;
  token: string;
}

/** True if a process with this pid exists (EPERM: exists, not ours). */
export function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err: any) {
    return err?.code === "EPERM";
  }
}

/** Parse a token file body; null if it is not a valid record. */
function parseRecord(text: string): CoreTokenRecord | null {
  try {
    const data = JSON.parse(text);
    if (
      data &&
      Number.isInteger(data.pid) &&
      typeof data.token === "string" &&
      data.token.trim()
    ) {
      return { pid: data.pid, token: data.token.trim() };
    }
  } catch {
    // Not a record.
  }
  return null;
}

/** A token file exists but must not be used. */
export class CoreTokenFileError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "CoreTokenFileError";
  }
}

const NOFOLLOW = fs.constants.O_NOFOLLOW ?? 0;
const PRIVATE_CHECKS = process.platform !== "win32";

/**
 * Write the token of the core on `port` (process `corePid`).
 *
 * An existing entry is replaced only if it is stale: a symlink (unlinked,
 * never followed), or a file whose recorded core is no longer alive (or is
 * this same core). A file of another live core is left alone.
 *
 * @throws CoreTokenFileError if a live core's file is already there.
 */
export function writeCoreTokenFile(
  port: number,
  token: string,
  corePid: number,
  home: string = os.homedir()
): CoreTokenFile {
  const dir = path.join(home, ".bindu");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const file = coreTokenPath(port, home);
  try {
    const st = fs.lstatSync(file);
    if (st.isDirectory()) {
      throw new CoreTokenFileError(`${file} is a directory`);
    }
    if (st.isFile()) {
      const existing = parseRecord(fs.readFileSync(file, "utf8"));
      if (existing && existing.pid !== corePid && isProcessAlive(existing.pid)) {
        throw new CoreTokenFileError(
          `${file} belongs to another running core (pid ${existing.pid}); left alone`
        );
      }
    }
    fs.unlinkSync(file); // stale file or symlink: removed, not followed
  } catch (err: any) {
    if (err?.code !== "ENOENT") throw err;
  }
  const fd = fs.openSync(
    file,
    fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | NOFOLLOW,
    0o600
  );
  const contents = JSON.stringify({ pid: corePid, token });
  try {
    fs.writeSync(fd, contents);
    const st = fs.fstatSync(fd);
    return { path: file, dev: st.dev, ino: st.ino, contents };
  } finally {
    fs.closeSync(fd);
  }
}

/** Remove the token file we wrote (only if it is still that same file). */
export function removeCoreTokenFile(handle: CoreTokenFile | undefined): void {
  if (!handle) return;
  try {
    const fd = fs.openSync(handle.path, fs.constants.O_RDONLY | NOFOLLOW);
    let ours: boolean;
    try {
      const st = fs.fstatSync(fd);
      ours =
        st.dev === handle.dev &&
        st.ino === handle.ino &&
        fs.readFileSync(fd, "utf8") === handle.contents;
    } finally {
      fs.closeSync(fd);
    }
    if (ours) fs.unlinkSync(handle.path);
  } catch {
    // Already gone, or replaced by a symlink: not ours.
  }
}

/**
 * Read the token for the core on `port`.
 *
 * Returns null if there is no file, it is not a valid record, or the core
 * it names is no longer alive (a file left behind by a crash).
 *
 * @throws CoreTokenFileError if the file is a symlink, not a regular file,
 *   owned by another user, or readable by group/others.
 */
export function readCoreTokenFile(
  port: number,
  home: string = os.homedir()
): string | null {
  const file = coreTokenPath(port, home);
  let st: fs.Stats;
  try {
    st = fs.lstatSync(file);
  } catch (err: any) {
    if (err?.code === "ENOENT") return null;
    throw err;
  }
  if (st.isSymbolicLink()) {
    throw new CoreTokenFileError(`${file} is a symbolic link; refusing to use it`);
  }
  if (!st.isFile()) {
    throw new CoreTokenFileError(`${file} is not a regular file; refusing to use it`);
  }
  if (PRIVATE_CHECKS) {
    const uid = typeof process.getuid === "function" ? process.getuid() : -1;
    if (st.uid !== uid) {
      throw new CoreTokenFileError(`${file} is owned by another user; refusing to use it`);
    }
    if ((st.mode & 0o077) !== 0) {
      throw new CoreTokenFileError(
        `${file} is readable by other users (mode ${(st.mode & 0o777).toString(8)}); ` +
          "refusing to use it"
      );
    }
  }
  const fd = fs.openSync(file, fs.constants.O_RDONLY | NOFOLLOW);
  try {
    const record = parseRecord(fs.readFileSync(fd, "utf8"));
    if (!record || !isProcessAlive(record.pid)) {
      return null; // unreadable, or its core is gone
    }
    return record.token;
  } finally {
    fs.closeSync(fd);
  }
}

/** Wait up to `timeoutMs` for a usable token file (its writer may lag). */
export async function waitForCoreTokenFile(
  port: number,
  timeoutMs: number,
  home: string = os.homedir()
): Promise<string | null> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const token = readCoreTokenFile(port, home);
    if (token || Date.now() >= deadline) return token;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}
