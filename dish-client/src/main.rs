// Adapted from bigmalloy/starlink-panel. See dish-client/LICENSE for the upstream license.
#![recursion_limit = "512"]

use clap::{Parser, ValueEnum};
use serde_json::{json, Value};
use starlink_grpc_client::space_x::api::device::{
    device_client::DeviceClient, dish_config::SnowMeltMode, dish_outage, request, response,
    DishClearObstructionMapRequest, DishConfig, DishGetHistoryResponse,
    DishGetObstructionMapRequest, DishGetObstructionMapResponse, DishGetStatusResponse,
    DishOutage, DishSetConfigRequest, DishStowRequest, GetHistoryRequest, GetStatusRequest,
    ObstructionMapReferenceFrame, RebootRequest, Request,
};
use starlink_grpc_client::space_x::api::satellites::network::UtDisablementCode;
use starlink_grpc_client::space_x::api::telemetron::public::integrations::RateLimitReason;
use std::io::Write;
use std::time::Duration;
use tokio::time::MissedTickBehavior;
use tonic::transport::{Channel, Endpoint};
use tonic::Code;

const OVERALL_TIMEOUT: Duration = Duration::from_secs(8);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(4);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(6);
/// After a failed read, `watch` waits this long before it reconnects.
const WATCH_RETRY: Duration = Duration::from_secs(1);

#[derive(Clone, Copy, ValueEnum)]
enum Command {
    /// Read dish telemetry, optionally with history and the obstruction map.
    Dish,
    Reboot,
    Stow,
    Unstow,
    /// Set the snow melt mode given with --mode.
    SnowMelt,
    ClearObstructionMap,
    /// Stream alignment readings, one JSON line each, until whoever reads them goes away.
    Watch,
}

#[derive(Clone, Copy, ValueEnum)]
enum SnowMelt {
    Auto,
    AlwaysOn,
    AlwaysOff,
}

#[derive(Parser)]
#[command(version, about)]
struct Args {
    #[arg(value_enum)]
    command: Command,

    #[arg(short = 'd', long = "dish", default_value = "http://192.168.100.1:9200")]
    address: String,

    /// Add the dish's per-second history to the telemetry.
    #[arg(long)]
    history: bool,

    /// Only return history samples newer than this sample counter.
    #[arg(long, value_name = "COUNTER")]
    since: Option<u64>,

    /// Add the obstruction map to the telemetry.
    #[arg(long)]
    obstruction_map: bool,

    /// Snow melt mode for the snow-melt command.
    #[arg(long, value_enum)]
    mode: Option<SnowMelt>,

    /// Milliseconds between readings for the watch command (50 to 5000).
    #[arg(long, value_name = "MS", default_value_t = 100)]
    interval_ms: u64,
}

/// An error reported to the caller as JSON. `kind` lets the dashboard pick its own wording.
struct Failure {
    kind: &'static str,
    message: String,
}

impl Failure {
    fn new(kind: &'static str, message: impl Into<String>) -> Self {
        Self { kind, message: message.into() }
    }

    fn json(&self) -> Value {
        json!({"error": self.message, "kind": self.kind})
    }
}

impl From<tonic::Status> for Failure {
    fn from(status: tonic::Status) -> Self {
        match status.code() {
            Code::Unimplemented => Self::new("unsupported", "This dish firmware does not support the request."),
            Code::PermissionDenied | Code::Unauthenticated => {
                Self::new("denied", "The dish refused the request. This firmware may only allow it from the Starlink app.")
            }
            Code::Unavailable => Self::new("unreachable", "The dish closed the connection."),
            Code::DeadlineExceeded | Code::Cancelled => Self::new("timeout", "The dish did not answer in time."),
            code => {
                let detail = status.message().trim();
                let detail = if detail.is_empty() { format!("{code:?}") } else { format!("{detail} ({code:?})") };
                Self::new("rpc", format!("The dish reported an error: {detail}"))
            }
        }
    }
}

type Result<T> = std::result::Result<T, Failure>;
type Client = DeviceClient<Channel>;

/// The proto name of an enum value, or `<PREFIX>_<number>` when this client does not know it yet.
macro_rules! enum_name {
    ($enum:ty, $value:expr, $prefix:literal) => {
        <$enum>::from_i32($value).map_or_else(
            || format!(concat!($prefix, "_{}"), $value),
            |known| known.as_str_name().to_owned(),
        )
    };
}

fn main() {
    let args = Args::parse();
    let runtime = match tokio::runtime::Builder::new_current_thread().enable_all().build() {
        Ok(runtime) => runtime,
        Err(error) => {
            println!("{}", Failure::new("internal", format!("Could not start the gRPC client: {error}")).json());
            return;
        }
    };
    if matches!(args.command, Command::Watch) {
        // Runs until stdout is closed, so the 8-second limit of the one-shot commands does not apply.
        runtime.block_on(watch(&args));
        return;
    }
    let output = runtime.block_on(async {
        match tokio::time::timeout(OVERALL_TIMEOUT, run(&args)).await {
            Ok(Ok(value)) => value,
            Ok(Err(failure)) => failure.json(),
            Err(_) => Failure::new("timeout", "The dish did not respond within 8 seconds.").json(),
        }
    });
    println!("{output}");
}

/// Reads the dish's alignment over one connection, as often as `--interval-ms` allows, and prints
/// each reading as a JSON line. A failed read prints an error line; the next one reconnects.
/// Stops when stdout is closed, which is how the dashboard ends the stream.
async fn watch(args: &Args) {
    let mut ticker = tokio::time::interval(Duration::from_millis(args.interval_ms.clamp(50, 5000)));
    ticker.set_missed_tick_behavior(MissedTickBehavior::Delay);
    let mut client: Option<Client> = None;
    let mut stdout = std::io::stdout().lock();
    loop {
        ticker.tick().await;
        let reading = match client.as_mut() {
            Some(connected) => alignment_reading(connected).await,
            None => match connect(&args.address).await {
                Ok(connected) => alignment_reading(client.insert(connected)).await,
                Err(failure) => Err(failure),
            },
        };
        let failed = reading.is_err();
        let line = reading.unwrap_or_else(|failure| failure.json());
        if writeln!(stdout, "{line}").and_then(|()| stdout.flush()).is_err() {
            return;
        }
        if failed {
            client = None;
            tokio::time::sleep(WATCH_RETRY).await;
            ticker.reset();
        }
    }
}

async fn alignment_reading(client: &mut Client) -> Result<Value> {
    let status = dish_status(client).await?;
    Ok(json!({
        "alignment": status["alignment"],
        "state": status["state"],
        "obstructed": status["obstruction"]["currently"],
    }))
}

async fn run(args: &Args) -> Result<Value> {
    let mut client = connect(&args.address).await?;
    match args.command {
        Command::Dish => {
            let mut output = dish_status(&mut client).await?;
            // History and the map are extras: a failure there must not hide the telemetry.
            if args.history {
                output["history"] = dish_history(&mut client, args.since).await.unwrap_or_else(|failure| failure.json());
            }
            if args.obstruction_map {
                output["obstruction_map"] = obstruction_map(&mut client).await.unwrap_or_else(|failure| failure.json());
            }
            Ok(output)
        }
        Command::Reboot => {
            match handle(&mut client, request::Request::Reboot(RebootRequest {})).await? {
                response::Response::Reboot(_) => Ok(json!({"success": true})),
                _ => Err(unexpected()),
            }
        }
        Command::Stow | Command::Unstow => {
            let unstow = matches!(args.command, Command::Unstow);
            match handle(&mut client, request::Request::DishStow(DishStowRequest { unstow })).await? {
                response::Response::DishStow(_) => Ok(json!({"success": true})),
                _ => Err(unexpected()),
            }
        }
        Command::SnowMelt => {
            let mode = match args.mode {
                Some(SnowMelt::Auto) => SnowMeltMode::Auto,
                Some(SnowMelt::AlwaysOn) => SnowMeltMode::AlwaysOn,
                Some(SnowMelt::AlwaysOff) => SnowMeltMode::AlwaysOff,
                None => return Err(Failure::new("invalid", "Choose a snow melt mode with --mode.")),
            };
            // Only the field with its apply flag set is changed; the rest of the config stays as it is.
            let mut dish_config = DishConfig { apply_snow_melt_mode: true, ..Default::default() };
            dish_config.set_snow_melt_mode(mode);
            let request = DishSetConfigRequest { dish_config: Some(dish_config) };
            match handle(&mut client, request::Request::DishSetConfig(request)).await? {
                response::Response::DishSetConfig(result) if result.error.is_empty() => Ok(json!({
                    "success": true,
                    "snow_melt": result.updated_dish_config.map_or(mode, |config| config.snow_melt_mode()).as_str_name(),
                })),
                response::Response::DishSetConfig(result) => {
                    Err(Failure::new("rpc", format!("The dish rejected the setting: {}", result.error)))
                }
                _ => Err(unexpected()),
            }
        }
        Command::ClearObstructionMap => {
            let request = request::Request::DishClearObstructionMap(DishClearObstructionMapRequest {});
            match handle(&mut client, request).await? {
                response::Response::DishClearObstructionMap(_) => Ok(json!({"success": true})),
                _ => Err(unexpected()),
            }
        }
        Command::Watch => Err(Failure::new("internal", "watch streams its readings and is not run here.")),
    }
}

async fn connect(address: &str) -> Result<Client> {
    let endpoint = Endpoint::from_shared(address.to_owned())
        .map_err(|_| Failure::new("invalid", "The dish address is not a valid gRPC endpoint."))?
        .connect_timeout(CONNECT_TIMEOUT)
        .timeout(REQUEST_TIMEOUT);
    let channel = endpoint
        .connect()
        .await
        .map_err(|_| Failure::new("unreachable", "Could not connect to the dish on its gRPC port."))?;
    Ok(DeviceClient::new(channel))
}

async fn handle(client: &mut Client, request: request::Request) -> Result<response::Response> {
    let response = client
        .handle(Request { request: Some(request), ..Default::default() })
        .await?
        .into_inner();
    if let Some(status) = response.status.as_ref().filter(|status| status.code != 0) {
        let code = Code::from_i32(status.code);
        return Err(tonic::Status::new(code, status.message.clone()).into());
    }
    response.response.ok_or_else(|| Failure::new("invalid", "The dish returned an empty response."))
}

fn unexpected() -> Failure {
    Failure::new("invalid", "The dish answered with an unexpected response.")
}

async fn dish_status(client: &mut Client) -> Result<Value> {
    match handle(client, request::Request::GetStatus(GetStatusRequest {})).await? {
        response::Response::DishGetStatus(dish) => Ok(status_json(&dish)),
        _ => Err(Failure::new("invalid", "The API returned no dish status. Is this address a Starlink dish?")),
    }
}

async fn dish_history(client: &mut Client, since: Option<u64>) -> Result<Value> {
    match handle(client, request::Request::GetHistory(GetHistoryRequest {})).await? {
        response::Response::DishGetHistory(history) => Ok(history_json(&history, since)),
        _ => Err(unexpected()),
    }
}

async fn obstruction_map(client: &mut Client) -> Result<Value> {
    let request = request::Request::DishGetObstructionMap(DishGetObstructionMapRequest {});
    match handle(client, request).await? {
        response::Response::DishGetObstructionMap(map) => obstruction_map_json(&map),
        _ => Err(unexpected()),
    }
}

/// The dish reports an `outage` only while one is in progress, so its absence means the link is up.
fn connection_state(disabled: bool, outage: Option<&str>, link_up: bool) -> String {
    if disabled {
        return "DISABLED".to_owned();
    }
    match outage {
        Some("NO_SCHEDULE") => "SEARCHING".to_owned(),
        Some(cause) => cause.to_owned(),
        None if link_up => "CONNECTED".to_owned(),
        None => "SEARCHING".to_owned(),
    }
}

fn rounded(value: f32, digits: i32) -> Value {
    if !value.is_finite() {
        return Value::Null;
    }
    if digits <= 0 {
        return json!(value.round() as i64);
    }
    let scale = 10f64.powi(digits);
    json!((f64::from(value) * scale).round() / scale)
}

fn finite(value: f32) -> Option<f32> {
    value.is_finite().then_some(value)
}

fn outage_json(outage: &DishOutage) -> Value {
    json!({
        "cause": enum_name!(dish_outage::Cause, outage.cause, "CAUSE"),
        // Seconds on the dish's own clock; the dashboard converts them to wall time.
        "start": outage.start_timestamp_ns as f64 / 1e9,
        "duration": outage.duration_ns as f64 / 1e9,
        "did_switch": outage.did_switch,
    })
}

fn status_json(dish: &DishGetStatusResponse) -> Value {
    let info = dish.device_info.as_ref();
    let obstruction = dish.obstruction_stats.as_ref();
    let alignment = dish.alignment_stats.as_ref();
    let alerts = dish.alerts.as_ref();
    let gps = dish.gps_stats.as_ref();
    let update = dish.software_update_stats.as_ref();
    let config = dish.config.as_ref();

    let rf_ready = dish.ready_states.as_ref().is_some_and(|ready| ready.rf);
    let latency_reported = dish.pop_ping_latency_ms.is_finite() && dish.pop_ping_latency_ms > 0.0;
    let disabled = UtDisablementCode::from_i32(dish.disablement_code)
        .is_some_and(|code| !matches!(code, UtDisablementCode::Okay | UtDisablementCode::UnknownState));
    let outage_cause = dish.outage.as_ref().map(|outage| enum_name!(dish_outage::Cause, outage.cause, "CAUSE"));
    let state = connection_state(disabled, outage_cause.as_deref(), rf_ready || latency_reported);
    let power = dish.upsu_stats.as_ref().map(|stats| stats.dish_power)
        .or_else(|| dish.aps_stats.as_ref().map(|stats| stats.dish_power))
        .filter(|watts| watts.is_finite() && *watts > 0.0);

    json!({
        "available": true,
        "state": state,
        "disablement": enum_name!(UtDisablementCode, dish.disablement_code, "CODE"),
        "outage": dish.outage.as_ref().map(outage_json),
        "uptime": dish.device_state.as_ref().map(|state| state.uptime_s),
        "hardware": info.map(|info| &info.hardware_version),
        "software": info.map(|info| &info.software_version),
        "dish_id": info.map(|info| &info.id),
        "country_code": info.map(|info| &info.country_code).filter(|code| !code.is_empty()),
        "bootcount": info.map(|info| info.bootcount).filter(|count| *count > 0),
        "latency_ms": latency_reported.then_some(dish.pop_ping_latency_ms),
        "drop_rate": finite(dish.pop_ping_drop_rate),
        "downlink_bps": finite(dish.downlink_throughput_bps),
        "uplink_bps": finite(dish.uplink_throughput_bps),
        "snr_above_noise": dish.is_snr_above_noise_floor,
        "snr_persistently_low": dish.is_snr_persistently_low,
        "eth_speed_mbps": (dish.eth_speed_mbps > 0).then_some(dish.eth_speed_mbps),
        "gps_sats": gps.map(|stats| stats.gps_sats),
        "gps_valid": gps.map(|stats| stats.gps_valid),
        "elevation_deg": finite(dish.boresight_elevation_deg),
        "azimuth_deg": finite(dish.boresight_azimuth_deg),
        "power_w": power,
        "obstruction": obstruction.map(|stats| json!({
            "fraction": finite(stats.fraction_obstructed),
            "time_fraction": finite(stats.time_obstructed),
            "currently": stats.currently_obstructed,
            "valid_s": finite(stats.valid_s),
            "patches_valid": stats.patches_valid,
            "avg_duration_s": stats.avg_prolonged_obstruction_valid
                .then_some(stats.avg_prolonged_obstruction_duration_s).and_then(finite),
            "avg_interval_s": stats.avg_prolonged_obstruction_valid
                .then_some(stats.avg_prolonged_obstruction_interval_s).and_then(finite),
        })),
        "alignment": alignment.map(|stats| json!({
            "attitude": stats.attitude_estimation_state().as_str_name(),
            "actuator_state": stats.actuator_state().as_str_name(),
            "tilt": finite(stats.tilt_angle_deg),
            "elevation": finite(stats.boresight_elevation_deg),
            "target_elevation": finite(stats.desired_boresight_elevation_deg),
            "azimuth": finite(stats.boresight_azimuth_deg),
            "target_azimuth": finite(stats.desired_boresight_azimuth_deg),
        })),
        "has_actuators": dish.has_actuators().as_str_name(),
        "stow_requested": dish.stow_requested,
        "alerts": alerts.map(|alerts| json!({
            "motors_stuck": alerts.motors_stuck,
            "thermal_throttle": alerts.thermal_throttle,
            "thermal_shutdown": alerts.thermal_shutdown,
            "power_supply_thermal_throttle": alerts.power_supply_thermal_throttle,
            "mast_not_near_vertical": alerts.mast_not_near_vertical,
            "unexpected_location": alerts.unexpected_location,
            "slow_ethernet_speeds": alerts.slow_ethernet_speeds,
            "slow_ethernet_speeds_100": alerts.slow_ethernet_speeds_100,
            "roaming": alerts.roaming,
            "install_pending": alerts.install_pending,
            "is_heating": alerts.is_heating,
            "is_power_save_idle": alerts.is_power_save_idle,
            "moving_while_not_mobile": alerts.moving_while_not_mobile,
            "moving_too_fast_for_policy": alerts.moving_too_fast_for_policy,
            "dbf_telem_stale": alerts.dbf_telem_stale,
            "low_motor_current": alerts.low_motor_current,
            "lower_signal_than_predicted": alerts.lower_signal_than_predicted,
            "obstruction_map_reset": alerts.obstruction_map_reset,
        })),
        "software_update": dish.software_update_state().as_str_name(),
        "update": {
            "reboot_ready": dish.swupdate_reboot_ready,
            "requires_reboot": update.is_some_and(|stats| stats.update_requires_reboot),
            "progress": update.map(|stats| stats.software_update_progress).and_then(finite),
        },
        "restrictions": {
            "downlink": enum_name!(RateLimitReason, dish.dl_bandwidth_restricted_reason, "REASON"),
            "uplink": enum_name!(RateLimitReason, dish.ul_bandwidth_restricted_reason, "REASON"),
        },
        "mobility_class": dish.mobility_class().as_str_name(),
        "class_of_service": dish.class_of_service().as_str_name(),
        "cell_disabled": dish.is_cell_disabled,
        "snow_melt": config.map(|config| config.snow_melt_mode().as_str_name()),
    })
}

/// The absolute counter of the first history sample to report, and how many samples follow it.
///
/// The dish keeps a ring buffer of `capacity` per-second samples; `current` counts every sample
/// written since boot, so sample `n` lives at index `n % capacity`.
fn history_window(current: u64, capacity: u64, since: Option<u64>) -> (u64, u64) {
    let available = current.min(capacity);
    let wanted = match since {
        Some(since) if since <= current => (current - since).min(available),
        // First request, or the counter restarted because the dish rebooted.
        _ => available,
    };
    (current - wanted, wanted)
}

fn history_json(history: &DishGetHistoryResponse, since: Option<u64>) -> Value {
    let capacity = history.pop_ping_drop_rate.len() as u64;
    let current = history.current;
    let (first, count) = history_window(current, capacity, since);
    let series = |values: &[f32], digits: i32| -> Value {
        if capacity == 0 || values.len() as u64 != capacity {
            return Value::Null; // this firmware does not record the series
        }
        (first..first + count).map(|sample| rounded(values[(sample % capacity) as usize], digits)).collect()
    };
    json!({
        "current": current,
        "count": count,
        "drop": series(&history.pop_ping_drop_rate, 4),
        "latency": series(&history.pop_ping_latency_ms, 1),
        "down": series(&history.downlink_throughput_bps, 0),
        "up": series(&history.uplink_throughput_bps, 0),
        "power": series(&history.power_in, 1),
        "outages": history.outages.iter().map(outage_json).collect::<Vec<_>>(),
    })
}

fn obstruction_map_json(map: &DishGetObstructionMapResponse) -> Result<Value> {
    let (rows, cols) = (map.num_rows as usize, map.num_cols as usize);
    if rows == 0 || cols == 0 || rows.checked_mul(cols) != Some(map.snr.len()) {
        return Err(Failure::new("invalid", "The dish returned an incomplete obstruction map."));
    }
    // Each cell is the share of clear signal in percent, or -1 where the dish has no data yet.
    let cells: Vec<i8> = map.snr.iter()
        .map(|snr| if snr.is_finite() && *snr >= 0.0 { (snr.min(1.0) * 100.0).round() as i8 } else { -1 })
        .collect();
    Ok(json!({
        "rows": rows,
        "cols": cols,
        "max_theta_deg": finite(map.max_theta_deg),
        "reference_frame": enum_name!(ObstructionMapReferenceFrame, map.map_reference_frame, "FRAME"),
        "cells": cells,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_window_before_the_buffer_wraps() {
        assert_eq!(history_window(5, 900, None), (0, 5));
        assert_eq!(history_window(5, 900, Some(3)), (3, 2));
        assert_eq!(history_window(5, 900, Some(5)), (5, 0));
    }

    #[test]
    fn history_window_after_the_buffer_wraps() {
        assert_eq!(history_window(1000, 900, None), (100, 900));
        assert_eq!(history_window(1000, 900, Some(990)), (990, 10));
        // A gap longer than the buffer can only be filled with what the dish still holds.
        assert_eq!(history_window(5000, 900, Some(10)), (4100, 900));
    }

    #[test]
    fn history_window_after_a_dish_reboot() {
        assert_eq!(history_window(40, 900, Some(123_456)), (0, 40));
        assert_eq!(history_window(0, 900, Some(7)), (0, 0));
        assert_eq!(history_window(12, 0, None), (12, 0));
    }

    #[test]
    fn history_is_unrolled_oldest_first() {
        // Counter 5 in a ring of 4: slots hold samples 4, 1, 2, 3.
        let history = DishGetHistoryResponse {
            current: 5,
            pop_ping_drop_rate: vec![0.4, 0.1, 0.2, 0.3],
            pop_ping_latency_ms: vec![40.0, 10.0, 20.0, 30.0],
            downlink_throughput_bps: vec![4.0, 1.0, 2.0, 3.0],
            uplink_throughput_bps: vec![4.0, 1.0, 2.0, 3.0],
            ..Default::default()
        };
        let all = history_json(&history, None);
        assert_eq!(all["count"], 4);
        assert_eq!(all["down"], json!([1, 2, 3, 4]));
        assert_eq!(all["latency"], json!([10.0, 20.0, 30.0, 40.0]));
        assert_eq!(all["power"], Value::Null);
        let recent = history_json(&history, Some(3));
        assert_eq!(recent["down"], json!([3, 4]));
        assert_eq!(recent["drop"], json!([0.3, 0.4]));
    }

    #[test]
    fn empty_history_does_not_panic() {
        let history = history_json(&DishGetHistoryResponse::default(), Some(3));
        assert_eq!(history["count"], 0);
        assert_eq!(history["down"], Value::Null);
    }

    #[test]
    fn state_follows_disablement_then_outage_then_link() {
        assert_eq!(connection_state(false, None, true), "CONNECTED");
        assert_eq!(connection_state(false, None, false), "SEARCHING");
        assert_eq!(connection_state(false, Some("NO_SCHEDULE"), true), "SEARCHING");
        assert_eq!(connection_state(false, Some("OBSTRUCTED"), true), "OBSTRUCTED");
        assert_eq!(connection_state(true, Some("NO_SATS"), true), "DISABLED");
    }

    #[test]
    fn status_uses_the_proto_names_for_disablement_codes() {
        let okay = status_json(&DishGetStatusResponse { disablement_code: 1, ..Default::default() });
        assert_eq!(okay["disablement"], "OKAY");
        assert_eq!(okay["state"], "SEARCHING");
        let disabled = status_json(&DishGetStatusResponse { disablement_code: 12, ..Default::default() });
        assert_eq!(disabled["disablement"], "ACCOUNT_DISABLED");
        assert_eq!(disabled["state"], "DISABLED");
        let unknown = status_json(&DishGetStatusResponse {
            disablement_code: 99,
            pop_ping_latency_ms: 30.0,
            ..Default::default()
        });
        assert_eq!(unknown["disablement"], "CODE_99");
        assert_eq!(unknown["state"], "CONNECTED");
    }

    #[test]
    fn obstruction_map_cells_are_percentages() {
        let map = DishGetObstructionMapResponse {
            num_rows: 2,
            num_cols: 2,
            snr: vec![-1.0, 0.0, 0.5, 1.0],
            ..Default::default()
        };
        assert_eq!(obstruction_map_json(&map).ok().unwrap()["cells"], json!([-1, 0, 50, 100]));
        let broken = DishGetObstructionMapResponse { num_rows: 3, num_cols: 3, snr: vec![1.0], ..Default::default() };
        assert!(obstruction_map_json(&broken).is_err());
    }
}
