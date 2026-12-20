<?php
/**
 * Uninstall cleanup for Pollen Connector: removes everything the plugin
 * created. Runs only through WordPress's uninstall flow.
 */

if ( ! defined( 'WP_UNINSTALL_PLUGIN' ) ) {
	exit;
}

global $wpdb;

// Queue table.
$wpdb->query( "DROP TABLE IF EXISTS {$wpdb->prefix}pollen_queue" );

// Summary cache on interest terms.
foreach ( array( 'pollen_summary', 'pollen_sources', 'pollen_generated_at', 'pollen_status' ) as $meta_key ) {
	$wpdb->delete( $wpdb->termmeta, array( 'meta_key' => $meta_key ) );
}

// Agent tasks and their results.
foreach ( array( 'pollen_agent_task', 'pollen_agent_result' ) as $post_type ) {
	$ids = $wpdb->get_col( $wpdb->prepare(
		"SELECT ID FROM {$wpdb->posts} WHERE post_type = %s", $post_type
	) );
	foreach ( $ids as $id ) {
		wp_delete_post( (int) $id, true );
	}
}

// Cron events and transients.
wp_clear_scheduled_hook( 'pollen_worker_tick' );
wp_clear_scheduled_hook( 'pollen_scan_tick' );
delete_transient( 'pollen_worker_lock' );
delete_transient( 'pollen_worker_calls_this_minute' );
