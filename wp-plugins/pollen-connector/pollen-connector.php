<?php
/**
 * Plugin Name: Pollen Connector
 * Description: Pre-generated Pollen topic summaries for interest popups, plus plain-language scheduled agent tasks. One shared queue and one worker own the whole Pollen API rate budget.
 * Version: 0.1.0
 * Author: Pollen / Organized Intelligence
 *
 * Configuration (wp-config.php, server-side only -- never put the key in the
 * database or a template):
 *   define( 'POLLEN_API_URL', 'https://pollen.organized.info' );
 *   define( 'POLLEN_API_KEY', '...' );
 * Optional:
 *   define( 'POLLEN_INTEREST_TAXONOMY', 'interest' );   // taxonomy holding profile interests
 *   define( 'POLLEN_SUMMARY_TTL_DAYS', 30 );
 *   define( 'POLLEN_WORKER_CALLS_PER_MIN', 4 );         // headroom under the API's 6/min
 *
 * WP-Cron on page views is too unreliable for the worker; run real cron:
 *   define( 'DISABLE_WP_CRON', true );
 *   * * * * * php /path/to/wp/wp-cron.php
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'POLLEN_CONNECTOR_VERSION', '0.1.0' );
define( 'POLLEN_CONNECTOR_DIR', plugin_dir_path( __FILE__ ) );

require_once POLLEN_CONNECTOR_DIR . 'includes/class-pollen-api.php';
require_once POLLEN_CONNECTOR_DIR . 'includes/class-pollen-queue.php';
require_once POLLEN_CONNECTOR_DIR . 'includes/class-pollen-summaries.php';
require_once POLLEN_CONNECTOR_DIR . 'includes/class-pollen-agent-tasks.php';
require_once POLLEN_CONNECTOR_DIR . 'includes/class-pollen-admin.php';

/** Queue table on activation. */
function pollen_connector_activate() {
	global $wpdb;
	$table   = $wpdb->prefix . 'pollen_queue';
	$charset = $wpdb->get_charset_collate();
	require_once ABSPATH . 'wp-admin/includes/upgrade.php';
	dbDelta( "CREATE TABLE {$table} (
		id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
		kind VARCHAR(20) NOT NULL,
		ref_id BIGINT UNSIGNED NOT NULL,
		prompt TEXT NOT NULL,
		status VARCHAR(12) NOT NULL DEFAULT 'queued',
		attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
		next_attempt_at DATETIME NOT NULL,
		last_error TEXT NULL,
		created_at DATETIME NOT NULL,
		updated_at DATETIME NOT NULL,
		PRIMARY KEY (id),
		KEY status_next (status, next_attempt_at),
		KEY kind_ref (kind, ref_id)
	) {$charset};" );

	if ( ! wp_next_scheduled( 'pollen_worker_tick' ) ) {
		wp_schedule_event( time() + 60, 'pollen_every_minute', 'pollen_worker_tick' );
	}
	if ( ! wp_next_scheduled( 'pollen_scan_tick' ) ) {
		wp_schedule_event( time() + 120, 'pollen_every_five_minutes', 'pollen_scan_tick' );
	}
}
register_activation_hook( __FILE__, 'pollen_connector_activate' );

function pollen_connector_deactivate() {
	wp_clear_scheduled_hook( 'pollen_worker_tick' );
	wp_clear_scheduled_hook( 'pollen_scan_tick' );
}
register_deactivation_hook( __FILE__, 'pollen_connector_deactivate' );

/** Cron schedules. */
function pollen_connector_cron_schedules( $schedules ) {
	$schedules['pollen_every_minute'] = array(
		'interval' => 60,
		'display'  => 'Every minute (Pollen worker)',
	);
	$schedules['pollen_every_five_minutes'] = array(
		'interval' => 300,
		'display'  => 'Every 5 minutes (Pollen scan)',
	);
	return $schedules;
}
add_filter( 'cron_schedules', 'pollen_connector_cron_schedules' );

/** The one worker: processes the shared queue under the rate budget. */
add_action( 'pollen_worker_tick', array( 'Pollen_Queue', 'work' ) );

/** The scan: stale/missing summaries and due agent tasks both feed the queue. */
function pollen_connector_scan() {
	Pollen_Summaries::scan_and_enqueue();
	Pollen_Agent_Tasks::enqueue_due_tasks();
}
add_action( 'pollen_scan_tick', 'pollen_connector_scan' );

/** REST: the popup reads cache only; a miss enqueues and says "soon". */
function pollen_connector_rest_routes() {
	register_rest_route( 'pollen/v1', '/summary', array(
		'methods'             => 'GET',
		'permission_callback' => '__return_true',
		'args'                => array(
			'term_id' => array( 'required' => true, 'type' => 'integer' ),
		),
		'callback'            => array( 'Pollen_Summaries', 'rest_get_summary' ),
	) );
}
add_action( 'rest_api_init', 'pollen_connector_rest_routes' );
