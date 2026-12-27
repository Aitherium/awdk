# LEGACY / SUPERSEDED BINARY FORMULA:
# The canonical MIT AitherShell (`awsh` v4.6.7+) is now maintained at
# https://github.com/Aitherium/awsh — install via:
#   uv tool install awsh-tui   (or: curl -fsSL https://a30.sh/awsh | sh / npm i -g @aitherium/awsh)
#
# Homebrew formula for legacy awsh 1.17.0 (bun-compiled binary) -- Aitherium tap.
#
#   brew tap aitherium/tap && brew install awsh
#
# Canonical upstream repository: https://github.com/Aitherium/awsh (MIT).
# Standalone installations are also available via:
#   uv tool install awsh-tui        # Python TUI + CLI (PyPI)
#   npm install -g @aitherium/awsh  # Zero-dependency Node CLI (npm)
#
# Updating for a new release:
#   1. Fetch the npm tarball metadata from https://registry.npmjs.org/@aitherium/awsh/<ver>
#   2. Update `url` and `sha256` below from the verified tarball bytes.
require "language/node"

class Awsh < Formula
  desc "Interactive terminal & multi-harness AI shell for AitherOS"
  homepage "https://github.com/Aitherium/awsh"
  url "https://registry.npmjs.org/@aitherium/awsh/-/awsh-4.6.7.tgz"
  sha256 "e88138c004a6bc1718b0fb1a50f6b9d0c65ae61a945999c2b2c108e1dc65104a"
  license "MIT"

  depends_on "node"

  def install
    system "npm", "install", *Language::Node.std_npm_install_args(libexec)
    bin.install_symlink Dir["#{libexec}/bin/*"]
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/awsh --version")
    assert_predicate bin/"aither", :exist?
  end
end
