#[tokio::main]
async fn main() -> std::process::ExitCode {
    codeguardian_cli::run().await
}
