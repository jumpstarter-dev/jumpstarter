//! Host-local policy for `jumpstarter-exec connect` (JEP-0021).
//!
//! The policy limits what the cluster can make this host do. It is set only
//! on the agent's command line, by whoever owns the host, and is never taken
//! from the cluster, so a compromised controller cannot widen it.
//!
//! - File operations accept only absolute paths inside the base directory.
//! - `Exec` runs in the base directory unless given a `cwd` inside it.
//! - With an allowlist, `argv[0]` must equal an allowed path exactly.
//! - `DYLD_*` and `LD_*` environment variables are refused, because they
//!   would let a caller inject code into an allowed binary.
//!
//! The allowlist is not a sandbox: an allowed command that can start a
//! service (`launchctl`, `systemctl --user`) can start any program as the
//! agent's account. The security boundary is that account.

use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};

/// Refused environment variable prefixes.
const DENIED_ENV_PREFIXES: &[&str] = &["DYLD_", "LD_"];

/// Why the policy refused a request.
#[derive(Debug, PartialEq, Eq)]
pub struct Denied(pub String);

impl std::fmt::Display for Denied {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

fn denied(msg: impl Into<String>) -> Denied {
    Denied(msg.into())
}

/// Policy for one `connect` agent.
#[derive(Clone, Debug)]
pub struct Policy {
    base_dir: PathBuf,
    allowed_commands: Option<Vec<String>>,
}

impl Policy {
    /// Build a policy. `base_dir` is created if missing and canonicalized, so
    /// later checks compare real paths. `allowed_commands` of `None` allows
    /// any command; entries must be absolute paths.
    pub fn new(base_dir: &Path, allowed_commands: Option<Vec<String>>) -> io::Result<Self> {
        if !base_dir.is_absolute() {
            return Err(io::Error::other(format!(
                "base directory must be absolute: {}",
                base_dir.display()
            )));
        }
        if let Some(cmds) = &allowed_commands {
            if let Some(bad) = cmds.iter().find(|c| !Path::new(c).is_absolute()) {
                return Err(io::Error::other(format!(
                    "allowed commands must be absolute paths: {bad}"
                )));
            }
        }
        fs::create_dir_all(base_dir)?;
        Ok(Self {
            base_dir: fs::canonicalize(base_dir)?,
            allowed_commands,
        })
    }

    /// The canonical base directory.
    pub fn base_dir(&self) -> &Path {
        &self.base_dir
    }

    /// Check an `Exec` request and return the directory it runs in.
    pub fn check_exec(
        &self,
        argv: &[String],
        env: &[(String, String)],
        cwd: Option<&str>,
    ) -> Result<PathBuf, Denied> {
        if let (Some(allowed), Some(program)) = (&self.allowed_commands, argv.first()) {
            if !allowed.iter().any(|a| a == program) {
                return Err(denied(format!(
                    "command not allowed by host policy: {program}"
                )));
            }
        }
        if let Some((key, _)) = env
            .iter()
            .find(|(k, _)| DENIED_ENV_PREFIXES.iter().any(|p| k.starts_with(p)))
        {
            return Err(denied(format!(
                "environment variable not allowed by host policy: {key}"
            )));
        }
        match cwd {
            None => Ok(self.base_dir.clone()),
            Some(dir) => self.resolve(dir),
        }
    }

    /// Resolve `path` for a file operation, or refuse it.
    ///
    /// The path must be absolute with no `..` components. Its deepest
    /// existing ancestor must canonicalize to a location inside the base
    /// directory, and a final component that is a symlink is refused. The
    /// result is that canonical ancestor joined with the remaining
    /// (not yet existing) components.
    pub fn resolve(&self, path: &str) -> Result<PathBuf, Denied> {
        let p = Path::new(path);
        if !p.is_absolute() {
            return Err(denied(format!("path must be absolute: {path}")));
        }
        let mut lexical = PathBuf::new();
        for c in p.components() {
            match c {
                Component::ParentDir => {
                    return Err(denied(format!("path must not contain '..': {path}")))
                }
                Component::CurDir => {}
                other => lexical.push(other),
            }
        }
        if let Ok(md) = fs::symlink_metadata(&lexical) {
            if md.file_type().is_symlink() {
                return Err(denied(format!("path is a symlink: {path}")));
            }
        }

        let mut ancestor = lexical.as_path();
        let mut rest: Vec<&std::ffi::OsStr> = Vec::new();
        while !ancestor.exists() {
            match (ancestor.parent(), ancestor.file_name()) {
                (Some(parent), Some(name)) => {
                    rest.push(name);
                    ancestor = parent;
                }
                _ => return Err(denied(format!("path has no existing ancestor: {path}"))),
            }
        }
        let canonical = fs::canonicalize(ancestor)
            .map_err(|e| denied(format!("cannot resolve {path}: {e}")))?;
        if !canonical.starts_with(&self.base_dir) {
            return Err(denied(format!(
                "path is outside the base directory {}: {path}",
                self.base_dir.display()
            )));
        }
        let mut resolved = canonical;
        for name in rest.iter().rev() {
            resolved.push(name);
        }
        Ok(resolved)
    }

    /// Like [`Policy::resolve`], but also refuses the base directory itself,
    /// for operations that write or remove the path.
    pub fn resolve_below(&self, path: &str) -> Result<PathBuf, Denied> {
        let resolved = self.resolve(path)?;
        if resolved == self.base_dir {
            return Err(denied(format!(
                "operation not allowed on the base directory itself: {path}"
            )));
        }
        Ok(resolved)
    }

    /// Names of the directories directly under the base directory, sorted.
    /// These are the instances the agent reports.
    pub fn instances(&self) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(&self.base_dir)
            .into_iter()
            .flatten()
            .flatten()
            .filter(|e| e.file_type().map(|t| t.is_dir()).unwrap_or(false))
            .filter_map(|e| e.file_name().into_string().ok())
            .filter(|n| !n.starts_with('.'))
            .collect();
        names.sort();
        names
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn policy(allowed: Option<Vec<&str>>) -> (TempDir, Policy) {
        let dir = TempDir::new().unwrap();
        let p = Policy::new(
            dir.path(),
            allowed.map(|v| v.into_iter().map(String::from).collect()),
        )
        .unwrap();
        (dir, p)
    }

    fn s(p: &Path) -> String {
        p.to_str().unwrap().to_string()
    }

    #[test]
    fn resolves_paths_inside_base() {
        let (_d, p) = policy(None);
        let base = p.base_dir().to_path_buf();
        assert_eq!(p.resolve(&s(&base)).unwrap(), base);
        assert_eq!(
            p.resolve(&s(&base.join("a/b/c.yaml"))).unwrap(),
            base.join("a/b/c.yaml")
        );
        assert_eq!(
            p.resolve(&format!("{}/./x", s(&base))).unwrap(),
            base.join("x")
        );
    }

    #[test]
    fn refuses_relative_and_parent_paths() {
        let (_d, p) = policy(None);
        let base = s(p.base_dir());
        assert!(p.resolve("relative/x").is_err());
        assert!(p.resolve(&format!("{base}/../etc/passwd")).is_err());
        assert!(p.resolve(&format!("{base}/a/../b")).is_err());
    }

    #[test]
    fn refuses_paths_outside_base() {
        let (_d, p) = policy(None);
        let other = TempDir::new().unwrap();
        assert!(p.resolve(&s(&other.path().join("x"))).is_err());
        assert!(p.resolve("/etc/hosts").is_err());
    }

    #[test]
    fn refuses_symlinked_ancestor_escaping_base() {
        let (_d, p) = policy(None);
        let outside = TempDir::new().unwrap();
        let link = p.base_dir().join("link");
        std::os::unix::fs::symlink(outside.path(), &link).unwrap();
        // Through the link: its canonical form is outside the base.
        assert!(p.resolve(&s(&link.join("x"))).is_err());
        // The link itself as the final component.
        assert!(p.resolve(&s(&link)).is_err());
    }

    #[test]
    fn refuses_symlink_final_component_inside_base() {
        let (_d, p) = policy(None);
        let target = p.base_dir().join("target");
        fs::write(&target, "x").unwrap();
        let link = p.base_dir().join("link");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(p.resolve(&s(&link)).is_err());
    }

    #[test]
    fn resolve_below_refuses_base_itself() {
        let (_d, p) = policy(None);
        let base = s(p.base_dir());
        assert!(p.resolve_below(&base).is_err());
        assert!(p.resolve_below(&format!("{base}/")).is_err());
        assert!(p.resolve_below(&format!("{base}/x")).is_ok());
    }

    #[test]
    fn allowlist_matches_exact_paths_only() {
        let (_d, p) = policy(Some(vec!["/bin/launchctl"]));
        let argv = |a: &str| vec![a.to_string(), "list".to_string()];
        assert!(p.check_exec(&argv("/bin/launchctl"), &[], None).is_ok());
        assert!(p.check_exec(&argv("launchctl"), &[], None).is_err());
        assert!(p.check_exec(&argv("/bin/sh"), &[], None).is_err());
        assert!(p.check_exec(&argv("/bin//launchctl"), &[], None).is_err());
    }

    #[test]
    fn no_allowlist_allows_any_command() {
        let (_d, p) = policy(None);
        assert!(p.check_exec(&["/bin/sh".into()], &[], None).is_ok());
    }

    #[test]
    fn refuses_loader_environment() {
        let (_d, p) = policy(None);
        let argv = ["/bin/true".to_string()];
        for key in ["DYLD_INSERT_LIBRARIES", "LD_PRELOAD", "LD_LIBRARY_PATH"] {
            let env = [(key.to_string(), "x".to_string())];
            assert!(p.check_exec(&argv, &env, None).is_err(), "{key}");
        }
        let env = [("PATH".to_string(), "/bin".to_string())];
        assert!(p.check_exec(&argv, &env, None).is_ok());
    }

    #[test]
    fn exec_cwd_defaults_to_base_and_is_confined() {
        let (_d, p) = policy(None);
        let argv = ["/bin/true".to_string()];
        assert_eq!(p.check_exec(&argv, &[], None).unwrap(), p.base_dir());
        assert!(p.check_exec(&argv, &[], Some("/")).is_err());
        let sub = p.base_dir().join("inst");
        assert_eq!(p.check_exec(&argv, &[], Some(&s(&sub))).unwrap(), sub);
    }

    #[test]
    fn rejects_bad_configuration() {
        let d = TempDir::new().unwrap();
        assert!(Policy::new(Path::new("relative"), None).is_err());
        assert!(Policy::new(d.path(), Some(vec!["jmp".into()])).is_err());
    }

    #[test]
    fn creates_missing_base_dir() {
        let d = TempDir::new().unwrap();
        let base = d.path().join("new/base");
        let p = Policy::new(&base, None).unwrap();
        assert!(p.base_dir().is_dir());
    }

    #[test]
    fn lists_instance_directories() {
        let (_d, p) = policy(None);
        fs::create_dir(p.base_dir().join("b")).unwrap();
        fs::create_dir(p.base_dir().join("a")).unwrap();
        fs::create_dir(p.base_dir().join(".hidden")).unwrap();
        fs::write(p.base_dir().join("file"), "x").unwrap();
        assert_eq!(p.instances(), vec!["a", "b"]);
    }
}
