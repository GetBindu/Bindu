/**
 * Per-user token file for a core this SDK started.
 *
 * When bindufy() spawns a core it makes up a per-launch token. A second
 * agent of the same user on the same machine finds that core already
 * listening and needs the token to register with it. The spawning SDK
 * writes the token to `~/.bindu/core-<port>.token` (directory 0700, file
 * 0600, created exclusively, never through a symlink) and removes it when
 * it exits. A second SDK reads it only if it is a regular file owned by the
 * current user and not readable by anyone else. The token is never logged.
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
 * Write `token` for the core on `port`, replacing a stale file or link.
 *
 * Stale entries (a file left by a crashed SDK, or a symlink) are unlinked,
 * never followed; the new file is created with O_EXCL and mode 0600.
 */
export function writeCoreTokenFile(
  port: number,
  token: string,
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
    fs.unlinkSync(file); // a regular file or a symlink: removed, not followed
  } catch (err: any) {
    if (err?.code !== "ENOENT") throw err;
  }
  const fd = fs.openSync(
    file,
    fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | NOFOLLOW,
    0o600
  );
  try {
    fs.writeSync(fd, token);
  } finally {
    fs.closeSync(fd);
  }
  const st = fs.lstatSync(file);
  return { path: file, dev: st.dev, ino: st.ino };
}

/** Remove the token file we wrote (only if it is still that same file). */
export function removeCoreTokenFile(handle: CoreTokenFile | undefined): void {
  if (!handle) return;
  try {
    const st = fs.lstatSync(handle.path);
    if (st.dev === handle.dev && st.ino === handle.ino) {
      fs.unlinkSync(handle.path);
    }
  } catch {
    // Already gone.
  }
}

/**
 * Read the token for the core on `port`, or return null if there is none.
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
    const token = fs.readFileSync(fd, "utf8").trim();
    if (!token) {
      throw new CoreTokenFileError(`${file} is empty`);
    }
    return token;
  } finally {
    fs.closeSync(fd);
  }
}
