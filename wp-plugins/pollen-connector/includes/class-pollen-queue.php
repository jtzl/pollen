<?php
/**
 * The shared queue and the ONE worker. Summaries and agent tasks both go
 * through here, so a single process owns the whole Pollen rate budget and
 * the two features cannot starve each other.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

class Pollen_Queue {

	const LOCK_KEY     = 'pollen_worker_lock';
	const BUDGET_KEY   = 'pollen_worker_calls_this_minute';
	const MAX_ATTEMPTS = 5;

	public static function table() {
		global $wpdb;
		return $wpdb->prefix . 'pollen_queue';
	}

	public static function calls_per_minute() {
		return defined( 'POLLEN_WORKER_CALLS_PER_MIN' ) ? max( 1, (int) POLLEN_WORKER_CALLS_PER_MIN ) : 4;
	}

	/** Enqueue once: an already queued/running item for the same thing is kept. */
	public static function enqueue( $kind, $ref_id, $prompt ) {
		global $wpdb;
		$table    = self::table();
		$existing = $wpdb->get_var( $wpdb->prepare(
			"SELECT id FROM {$table} WHERE kind = %s AND ref_id = %d AND status IN ('queued','running') LIMIT 1",
			$kind, $ref_id
		) );
		if ( $existing ) {
			return (int) $existing;
		}
		$now = current_time( 'mysql', true );
		$wpdb->insert( $table, array(
			'kind'            => $kind,
			'ref_id'          => $ref_id,
			'prompt'          => $prompt,
			'status'          => 'queued',
			'attempts'        => 0,
			'next_attempt_at' => $now,
			'created_at'      => $now,
			'updated_at'      => $now,
		) );
		return (int) $wpdb->insert_id;
	}

	/**
	 * One worker tick. Claims due items one at a time; each generation takes
	 * 30-60s, so a tick usually completes one item. A transient lock keeps
	 * ticks from overlapping, and a per-minute counter caps API calls under
	 * the budget even if ticks ever do overlap.
	 */
	public static function work() {
		if ( ! Pollen_API::configured() ) {
			return;
		}
		if ( false !== get_transient( self::LOCK_KEY ) ) {
			return; // previous tick still running
		}
		set_transient( self::LOCK_KEY, 1, 3 * MINUTE_IN_SECONDS );
		try {
			self::process_due_items();
		} finally {
			delete_transient( self::LOCK_KEY );
		}
	}

	private static function budget_left() {
		$minute = gmdate( 'YmdHi' );
		$row    = get_transient( self::BUDGET_KEY );
		$used   = ( is_array( $row ) && isset( $row['minute'] ) && $row['minute'] === $minute ) ? (int) $row['count'] : 0;
		return self::calls_per_minute() - $used;
	}

	private static function spend_budget() {
		$minute = gmdate( 'YmdHi' );
		$row    = get_transient( self::BUDGET_KEY );
		$used   = ( is_array( $row ) && isset( $row['minute'] ) && $row['minute'] === $minute ) ? (int) $row['count'] : 0;
		set_transient( self::BUDGET_KEY, array( 'minute' => $minute, 'count' => $used + 1 ), 2 * MINUTE_IN_SECONDS );
	}

	private static function process_due_items() {
		global $wpdb;
		$table = self::table();
		// A tick lives well under PHP's execution limits: at most 2 items.
		for ( $i = 0; $i < 2; $i++ ) {
			if ( self::budget_left() < 1 ) {
				return;
			}
			$now  = current_time( 'mysql', true );
			$item = $wpdb->get_row( $wpdb->prepare(
				"SELECT * FROM {$table} WHERE status = 'queued' AND next_attempt_at <= %s ORDER BY id ASC LIMIT 1",
				$now
			) );
			if ( ! $item ) {
				return;
			}
			$wpdb->update( $table,
				array( 'status' => 'running', 'updated_at' => $now ),
				array( 'id' => $item->id, 'status' => 'queued' )
			);
			self::spend_budget();
			$result = Pollen_API::generate( $item->prompt );
			self::finish_item( $item, $result );
			if ( ! empty( $result['rate_limited'] ) ) {
				return; // the API said slow down; stop this tick entirely
			}
		}
	}

	private static function finish_item( $item, $result ) {
		global $wpdb;
		$table = self::table();
		$now   = current_time( 'mysql', true );
		if ( $result['ok'] ) {
			$wpdb->update( $table,
				array( 'status' => 'done', 'last_error' => null, 'updated_at' => $now ),
				array( 'id' => $item->id )
			);
			if ( 'summary' === $item->kind ) {
				Pollen_Summaries::store_result( (int) $item->ref_id, $result['text'], $result['sources'] );
			} elseif ( 'agent_task' === $item->kind ) {
				Pollen_Agent_Tasks::store_result( (int) $item->ref_id, $result['text'], $result['sources'] );
			}
			return;
		}
		$attempts = (int) $item->attempts + ( empty( $result['rate_limited'] ) ? 1 : 0 );
		if ( ! $result['retryable'] || $attempts >= self::MAX_ATTEMPTS ) {
			$wpdb->update( $table,
				array( 'status' => 'failed', 'attempts' => $attempts, 'last_error' => $result['error'], 'updated_at' => $now ),
				array( 'id' => $item->id )
			);
			if ( 'summary' === $item->kind ) {
				Pollen_Summaries::mark_failed( (int) $item->ref_id );
			}
			return;
		}
		// Exponential backoff: 5, 10, 20, 40 minutes.
		$delay_min = 5 * pow( 2, max( 0, $attempts - 1 ) );
		$next      = gmdate( 'Y-m-d H:i:s', time() + $delay_min * 60 );
		$wpdb->update( $table,
			array(
				'status'          => 'queued',
				'attempts'        => $attempts,
				'next_attempt_at' => $next,
				'last_error'      => $result['error'],
				'updated_at'      => $now,
			),
			array( 'id' => $item->id )
		);
	}
}
